"""The track editor's routes, on real files, and the check a playlist gets before import."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sqlalchemy import select

from service.api.routes import tracks
from service.core.models import TrackCandidate
from service.db.schema import Track, TrackFile
from service.library import tagger
from service.providers import ytdlp
from tests.integration.test_library_pages import client, own, sessions, text  # noqa: F401  (fixtures)

TONE = Path(__file__).parents[1] / "fixtures/audio/tone_1s.wav"
SONG = "Björk-Jóga"
FIELDS = {"title": "Jóga", "artist": "Björk", "album": "Homogenic", "year": "", "track_number": "2",
          "mb_recording_id": f"rec-{SONG}", "genre": "Electronic"}


@pytest.fixture
async def song(client, sessions, monkeypatch):  # noqa: F811
    async def nothing(*_args, **_kwargs):
        return None
    monkeypatch.setattr(tracks, "_do_scans", nothing)
    await own(sessions, "Björk", "Homogenic", "Jóga", "Hunter", genre="Electronic", track_number=2)
    async with sessions() as session:
        file = await session.scalar(select(TrackFile).where(TrackFile.track_id == SONG))
        path = Path(file.path).with_suffix(".wav")
        shutil.copyfile(TONE, path)
        file.path = str(path)
        await session.commit()
    return path


async def test_saving_writes_the_file_and_answers_with_its_row(client, song) -> None:  # noqa: F811
    saved = await client.post(f"/library/tracks/{SONG}/save-tags", data={**FIELDS, "title": "Jóga (Live)"})
    assert 'class="browse-row"' in saved.text and "Jóga (Live)" in text(saved)
    assert tagger.read_tags(song).title == "Jóga (Live)"
    row = await client.post(f"/library/tracks/{SONG}/save-tags", data={**FIELDS, "row": "artist"})
    assert 'class="track-row"' in row.text and "browse-row" not in row.text


async def test_an_emptied_field_keeps_what_is_there(client, sessions, song) -> None:  # noqa: F811
    empty = {name: "" for name in FIELDS}
    assert "Nothing would change" in text(await client.post(f"/library/tracks/{SONG}/save-tags/preview", data=empty))
    await client.post(f"/library/tracks/{SONG}/save-tags", data=empty)
    async with sessions() as session:
        track = await session.get(Track, SONG)
        assert (track.title, track.genre, track.track_number, track.musicbrainz_recording_id) == ("Jóga", "Electronic", 2, f"rec-{SONG}")
        assert track.album_id == "Björk-Homogenic"


async def test_a_file_that_cannot_be_written_leaves_the_form_alone(client, song, monkeypatch) -> None:  # noqa: F811
    def fail(*_args, **_kwargs):
        raise OSError("read-only <disk>")
    monkeypatch.setattr(tagger, "write_tags", fail)
    failed = await client.post(f"/library/tracks/{SONG}/save-tags", data={**FIELDS, "title": "Other"})
    assert failed.headers["HX-Retarget"] == "#editor-error" and failed.headers["X-Feedback-Level"] == "error"
    assert "read-only &lt;disk&gt;" in failed.text


async def test_the_editor_knows_which_row_it_came_from(client, song) -> None:  # noqa: F811
    assert f'hx-target="#browse-{SONG}"' in (await client.get(f"/library/tracks/{SONG}/edit-card")).text
    assert f'hx-target="#altrack-{SONG}"' in (await client.get(f"/library/tracks/{SONG}/edit-card?album_id=x")).text


async def test_a_single_s_cover_is_not_given_to_its_neighbours(client, sessions, song, monkeypatch) -> None:  # noqa: F811
    """Singles by one artist share a folder, so a cover.jpg there would be everyone's."""
    from service.metadata import artwork
    monkeypatch.setattr(artwork, "_image_too_small", lambda *_: False)
    picture = {"cover": ("c.jpg", b"\xff\xd8\xff\xe0picture", "image/jpeg")}
    assert "Cover saved" in text(await client.post(f"/library/tracks/{SONG}/upload-art", files=picture))
    assert (song.parent / "cover.jpg").exists()
    (song.parent / "cover.jpg").unlink()
    async with sessions() as session:
        (await session.get(Track, SONG)).album_id = None
        await session.commit()
    await client.post(f"/library/tracks/{SONG}/upload-art", files=picture)
    assert not (song.parent / "cover.jpg").exists()


async def test_a_playlist_with_a_song_we_have(client, sessions, monkeypatch) -> None:  # noqa: F811
    """It is found by its name, which used to fail on loading the artist it was compared with."""
    await own(sessions, "Fleetwood Mac", "Rumours", "Dreams", duration_seconds=257)

    async def resolve(self, url):
        return "Sunday", "YouTube", [
            TrackCandidate(provider="ytdlp", provider_ref="https://youtu.be/1", title="Dreams", artist="Fleetwood Mac", duration_seconds=258),
            TrackCandidate(provider="ytdlp", provider_ref="https://youtu.be/2", title="New song", artist="Someone")]
    monkeypatch.setattr(ytdlp.YtdlpProvider, "resolve_playlist", resolve)
    page = text(await client.post("/playlists/resolve", data={"url": "https://youtube.com/playlist?list=x"}))
    assert "2 tracks · 1 in your library" in page and "1 selected" in page
