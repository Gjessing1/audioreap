"""Deterministic UI audit server; no live DB, workers or external providers.

Run from the repository root:
  .venv/bin/python -m uvicorn tests.e2e.acquisition_preview:app --port 8018
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from fastapi import Depends, FastAPI, Form, Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from service.acquisition import queue
from service.api.routes import acquire, discography, jobs, pictures
from service.api.shared import _acquisition_receipt
from service.api.webui import router
from service.config import settings
from service.core.models import TrackCandidate
from service.db.schema import (
    AcquisitionJobRow,
    Album,
    AlbumAcquisitionJob,
    Artist,
    Base,
    ReplacementRequest,
    Track,
    TrackFile,
)
from service.db.session import get_session
from service.metadata import artwork, musicbrainz, suggest
from service.navidrome import client as navidrome
from service.providers import ytdlp
from tests.unit.test_jobs_triage import _row
from tests.unit.test_template_contracts import _meta

ROOT = Path(__file__).resolve().parents[2]
AUDIT_DIR = Path(tempfile.mkdtemp(prefix="audioreap-ui-audit-"))
settings.music_dir = AUDIT_DIR / "music"
settings.staging_dir = AUDIT_DIR / "staging"
settings.cache_dir = AUDIT_DIR / "cache"
settings.data_dir = AUDIT_DIR
settings.tmp_acquire_dir = AUDIT_DIR / "tmp"
settings.navidrome_url = ""
settings.private_subdir = ""
settings.lyrics_enabled = False
engine = create_async_engine("sqlite+aiosqlite:///:memory:")
sessions = async_sessionmaker(engine, expire_on_commit=False)

ARTISTS = [
    ("Daft Punk", "French electronic duo", 1.0),
    ("Daft Punk Tribute Orchestra & Friends", "Live orchestral tribute ensemble, not the original duo", .86),
    ("Daft Punk Experience", "Italian tribute band", .82),
    ("Daft Punk NFT", "", .72),
    ("Digital Punk", "Dutch hardstyle DJ", .68),
    ("Daft", "Russian metal band from the 1990s", .65),
    ("3 Daft Monkeys", "English folk band", .6),
    ("Björk & the Reykjavík Chamber Ensemble", "Icelandic experimental ensemble", .55),
]
TITLES = [
    "Harder, Better, Faster, Stronger (Official Video — Extended Remastered Edition)",
    "Get Lucky (Official Audio) feat. Pharrell Williams and Nile Rodgers",
    "Instant Crush (Official Video) ft. Julian Casablancas",
    "Around the World (Live at the Pyramid Stage, Full Performance)",
    "Something About Us / Digital Love — Acoustic Cover by The Midnight Orchestra",
]


def candidates():
    return [dict(title=title, artist="Daft Punk Official", duration_seconds=223 + i,
                 provider_ref=f"https://www.youtube.com/watch?v=demo{i}", thumbnail_url=None,
                 candidate_json=TrackCandidate(provider="ytdlp", provider_ref=f"https://youtu.be/demo{i}",
                                               title=title, artist="Daft Punk").model_dump_json(),
                 owned_title=None, owned_artist=None) for i, title in enumerate(TITLES)]


async def cloud(*args, **kwargs):
    return candidates()


def _id(n):
    return f"00000000-0000-4000-8000-{n:012d}"


RELEASES = [musicbrainz.MBReleaseGroup(_id(n), title, year, kind, official) for n, (title, year, kind, official) in enumerate([
    ("Homework", 1997, "Album", True), ("Discovery", 2001, "Album", True),
    ("Human After All", 2005, "Album", True), ("Random Access Memories", 2013, "Album", True),
    ("Random Access Memories (10th Anniversary Edition)", 2023, "Album", True),
    ("Homework (25th Anniversary Edition)", 2022, "Album", True),
    ("TRON: Legacy — Original Motion Picture Soundtrack (Deluxe Edition)", 2010, "Soundtrack", True),
    ("Alive 1997", 2001, "Live", True), ("Alive 2007", 2007, "Live", True),
    ("Musique, Volume 1: 1993–2005", 2006, "Compilation", True),
    ("Da Funk", 1995, "Single", True), ("Around the World", 1997, "Single", True),
    ("One More Time", 2000, "Single", True), ("Get Lucky", 2013, "Single", True),
    ("Live at Coachella", 2006, "Album", False), ("Rare Demos", None, "Album", False),
])]


def release_groups(mbid, cache_dir=None, max_age=None):
    return "Daft Punk", RELEASES


def album_search(q, limit=12, cache_dir=None):
    return [musicbrainz.MBReleaseGroupMatch(
        release_group_id=rg.release_group_id, title=rg.title, artist="Daft Punk",
        release_type=rg.release_type, year=str(rg.year or ""), disambiguation="",
    ) for rg in RELEASES[:7]]


def related(mbid, cache_dir=None):
    return [musicbrainz.MBRelatedArtist(_id(100 + n), name, relation, "", description, kind)
            for n, (name, relation, description, kind) in enumerate([
        ("Thomas Bangalter", "member", "Former member of Daft Punk (keyboard)", "group"),
        ("Guy-Manuel de Homem-Christo", "member", "Former member of Daft Punk", "group"),
        ("Darlin’", "member", "Daft Punk was a member", "group"),
        ("Nile Rodgers", "supporting musician", "Has played with Daft Punk (guitar)", "guest")])]


SIMILAR = ["Justice", "Cassius", "Fatboy Slim", "The Chemical Brothers", "Moby", "Étienne de Crécy",
           "Yuksek", "Kavinsky", "Daft Punk"]


async def picture(name, size):
    """Most artists have one; "Moby" stands for those that don't."""
    return None if name == "Moby" else await _colour(f"artist-{name}")


async def group_cover(release_group_id, cache_dir):
    return None if release_group_id == RELEASES[-1].release_group_id else await _colour(release_group_id)


async def _colour(key):
    path = AUDIT_DIR / f"{abs(hash(key))}.jpg"
    if not path.exists():
        colour = ["0x7a3b2e", "0x2e4a7a", "0x33604a", "0x6a5a2c", "0x5a2e6a", "0x2c6268"][abs(hash(key)) % 6]
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={colour}:s=300x300:d=1",
                        "-frames:v", "1", str(path)], check=True)
    return path


acquire._search_cloud_candidates = cloud
musicbrainz.search_artists = discography.search_artists = lambda *args: [SimpleNamespace(
    artist_id=f"artist-{i}", name=name, disambiguation=detail, score=score,
) for i, (name, detail, score) in enumerate(ARTISTS)]
musicbrainz.search_artists_by_tag = lambda *args: [musicbrainz.MBArtist(
    _id(200 + i), name, detail or None, score, tags=["electronic", "house"],
) for i, (name, detail, score) in enumerate(ARTISTS)]
musicbrainz.search_albums = album_search
discography.get_artist_release_groups = release_groups
discography.get_related_artists = suggest.get_related_artists = related
discography.get_similar_artists = suggest.get_similar_artists = lambda name, cache_dir=None: SIMILAR
pictures.artist_portrait = picture
pictures.release_group_cover = group_cover
ytdlp.yt_search_ranked = lambda *args, **kwargs: [dict(
    title=title, artist="Daft Punk Official", channel="Daft Punk Official", duration_seconds=223,
    provider_ref=f"https://youtu.be/demo{i}", score=.93 - i / 10, is_official=not i, is_explicit=False,
    is_live="Live" in title, source_bitrate_kbps=160, thumbnail_url=None,
) for i, title in enumerate(TITLES)]
musicbrainz.get_release_group_tracks = lambda *args: SimpleNamespace(
    album_title="TRON: Legacy — The Complete Original Motion Picture Soundtrack (Deluxe Edition)",
    artist="Daft Punk", release_id="release-demo", is_compilation=False, year=2010,
    tracks=[SimpleNamespace(recording_id=f"recording-{i}", title=title, number=i + 1,
                            disc=1, duration_seconds=223 + i, artist="Daft Punk")
            for i, title in enumerate([*TITLES[:2], "Derezzed — Extended Cinematic Reprise",
                                       "The Grid (Complete Score Version)", "End of Line (Original Album Mix)"])],
)


async def cover(release_mbid=None, thumbnail_url=None, cache_dir=None):
    """A plain colour per release; nothing for releases named "bare", as in real life."""
    if not release_mbid or release_mbid.startswith("bare"):
        return None
    colour = {"release-tron": "0x1b4b8f", "release-disc": "0x8a4b1b"}.get(release_mbid, "0x3b6b4b")
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={colour}:s=600x600:d=1",
         "-frames:v", "1", "-f", "mjpeg", "-"], capture_output=True, check=True).stdout


artwork.fetch_artwork = cover


@asynccontextmanager
async def no_redis():
    yield None


@asynccontextmanager
async def no_queue():
    async def enqueue_job(*args, **kwargs):
        return None
    yield SimpleNamespace(enqueue_job=enqueue_job)


async def no_scan(*args, **kwargs):
    return None


# Approving really tags and files the track, in the temporary folders, and stops there.
jobs._approval_redis = no_redis
jobs.arq_pool = queue.arq_pool = no_queue
navidrome.trigger_scan = no_scan
jobs._mb_recording_search = lambda *args, **kwargs: []


async def session_dep():
    async with sessions() as session:
        yield session


@asynccontextmanager
async def lifespan(app):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    settings.staging_dir.mkdir(parents=True)
    settings.tmp_acquire_dir.mkdir(parents=True)
    settings.music_dir.mkdir(parents=True)
    now = datetime.now(UTC).replace(tzinfo=None)
    async with sessions() as session:
        artist = Artist(id="artist-library", name="Daft Punk", musicbrainz_artist_id="artist-0", created_at=now, updated_at=now)
        album = Album(id="album-library", title="TRON: Legacy — Original Motion Picture Soundtrack (Deluxe Edition)",
                      artist=artist, year=2010, mb_release_group_id=_id(6), created_at=now, updated_at=now)
        session.add_all([artist, album])
        for i in range(8):
            track = Track(id=f"local-{i}", title=TITLES[i % 5], artist=artist, album=album,
                          created_at=now, updated_at=now)
            path = settings.music_dir / f"local-{i}.wav"
            shutil.copyfile(ROOT / "tests/fixtures/audio/tone_1s.wav", path)
            session.add(TrackFile(track=track, path=str(path), codec="pcm", container="wav", created_at=now))
        for name, extra in [
            ("flagged", {"force_staging_reason": "Duration mismatch: expected 3:43, downloaded 5:27. This may be a live performance or a different recording."}),
            ("probable", {"mb_match_source": "text_search", "text_search_similarity": .72}),
            ("verified", {"mb_match_source": "acoustid", "mb_from_acoustid": True}),
            ("enrichment", {"is_enrichment": True, "current_title": "Old title", "mb_match_source": "text_search"}),
            ("missing", {}),
        ]:
            meta = {**_meta(), "title": "Harder, Better, Faster, Stronger (Extended Album Version)",
                    "artist": "Daft Punk", "album": "Discovery", "mb_match_source": "text_search",
                    "source_title": TITLES[0], "source_channel": "Daft Punk Official",
                    "source_url": "https://www.youtube.com/watch?v=demo1234567", "source_duration_seconds": 327,
                    "expected_duration_seconds": 223,
                    **extra}
            path = settings.staging_dir / f"{name}.wav"
            if name != "missing":
                shutil.copyfile(ROOT / "tests/fixtures/audio/tone_1s.wav", path)
            session.add(_row(f"demo-{name}", "needs_review", now, staging_path=path, meta=meta))
        failed = _row("demo-failed", "failed", now)
        failed.error = "This video is no longer available. Choose a different source to download this track, or retry if the provider was temporarily unavailable."
        session.add_all([failed, _row("demo-active", "queued", now), _row("demo-completed", "done", now)])
        session.add(AlbumAcquisitionJob(id="demo-album", provider="musicbrainz", album_ref="release-demo",
            album_title="TRON: Legacy — Complete Original Motion Picture Soundtrack (Deluxe Edition)",
            album_artist="Daft Punk", track_count=2, state="done", created_at=now, updated_at=now))
        for i in range(2):
            path = settings.staging_dir / f"album-{i}.wav"
            shutil.copyfile(ROOT / "tests/fixtures/audio/tone_1s.wav", path)
            meta = {**_meta(), "title": f"Album track {i + 1}", "artist": "Daft Punk",
                    "source_title": TITLES[i], "mb_match_source": "locked_recording",
                    "source_url": f"https://youtu.be/album{i}",
                    "force_staging_reason": "Different live recording — compare the source before saving" if i else None}
            row = _row(f"demo-album-{i}", "needs_review", now, staging_path=path, meta=meta)
            row.album_job_id = "demo-album"
            session.add(row)
        # A whole album asked for in the player, and one still on its way.
        session.add(AlbumAcquisitionJob(id="demo-long", provider="musicbrainz", album_ref="release-disc",
            album_title="Discovery", album_artist="Daft Punk", track_count=14, state="done",
            requested_by="listener", created_at=now, updated_at=now))
        songs = ["One More Time", "Aerodynamic", "Digital Love", "Harder, Better, Faster, Stronger",
                 "Crescendolls", "Nightvision", "Superheroes", "High Life", "Something About Us",
                 "Voyager", "Veridis Quo", "Short Circuit", "Face to Face", "Too Long"]
        for i, song in enumerate(songs):
            path = settings.staging_dir / f"long-{i}.wav"
            shutil.copyfile(ROOT / "tests/fixtures/audio/tone_1s.wav", path)
            meta = {**_meta(), "title": song, "artist": "Daft Punk", "album": "Discovery", "year": 2001,
                    "track_number": i + 1, "mb_release_id": "release-disc", "source_title": f"Daft Punk - {song}" + (" (Live 2007)" if i == 8 else ""),
                    "source_duration_seconds": 192 if i == 8 else 224,
                    "mb_match_source": "locked_recording", "mb_from_acoustid": i != 6,
                    "acoustid_confidence": .97 - i / 200,
                    "force_staging_reason": "Expected 4:58, got 3:12" if i == 8 else None}
            row = _row(f"demo-long-{i}", "needs_review", now, staging_path=path, meta=meta)
            row.album_job_id, row.requested_by = "demo-long", "listener"
            row.candidate_json = TrackCandidate(
                provider="ytdlp", provider_ref="https://youtu.be/long", title=song, artist="Daft Punk",
                album="Discovery", duration_seconds=298 if i == 8 else 224,
                mb_recording_id=f"recording-{i}", album_locked=True).model_dump_json()
            session.add(row)
        session.add(AlbumAcquisitionJob(id="demo-running", provider="musicbrainz", album_ref=f"mbid:{_id(0)}",
            album_title="Homework", album_artist="Daft Punk", track_count=3, state="running",
            created_at=now, updated_at=now))
        for i, state in enumerate(("downloading", "queued", "processing")):
            row = _row(f"demo-running-{i}", state, now)
            row.album_job_id = "demo-running"
            session.add(row)
        # Still waiting for its track list, and one that never got it.
        for name, state in (("fetching", "queued"), ("lost", "failed")):
            session.add(AlbumAcquisitionJob(id=f"demo-{name}", provider="ytdlp", album_ref=f"mbid:{_id(3 if state == 'queued' else 2)}",
                album_title=RELEASES[3 if state == "queued" else 2].title, album_artist="Daft Punk",
                state=state, created_at=now, updated_at=now))
        session.add(ReplacementRequest(id="demo-mark", song_id="song", title="Around the World",
                                       artist="Daft Punk", album="Homework", requested_by="listener",
                                       reason="live", note="Sounds like the Alive 2007 version",
                                       track_id="local-1", created_at=now))
        await session.commit()
    yield
    await engine.dispose()
    shutil.rmtree(AUDIT_DIR)


app = FastAPI(lifespan=lifespan)
app.include_router(router)
app.mount("/static", StaticFiles(directory=ROOT / "service/static"), name="static")
app.dependency_overrides[get_session] = session_dep


@app.get("/__audit__")
async def audit_marker():
    return {"isolated_acquisition_fixture": True}


@app.post("/api/acquire")
async def demo_acquire(request: Request, candidate_json: str = Form(...),
                       session: AsyncSession = Depends(get_session)):
    """Simulate a finished download; the actual UI and Jobs routes handle the handoff."""
    candidate = TrackCandidate.model_validate_json(candidate_json)
    now = datetime.now(UTC).replace(tzinfo=None)
    job_id = "demo-acquired"
    existing = await session.get(AcquisitionJobRow, job_id)
    if not existing:
        path = settings.staging_dir / "acquired.wav"
        shutil.copyfile(ROOT / "tests/fixtures/audio/tone_1s.wav", path)
        meta = {**_meta(), "title": candidate.title, "artist": candidate.artist,
                "source_title": candidate.title, "source_url": candidate.provider_ref}
        row = _row(job_id, "needs_review", now, staging_path=path, meta=meta)
        row.candidate_json = candidate.model_dump_json()
        row.resolved_metadata_json = json.dumps(meta)
        session.add(row)
        await session.commit()
    return _acquisition_receipt(request, job_id=job_id, title=candidate.title,
                                artist=candidate.artist, state="needs_review", created=not existing)
