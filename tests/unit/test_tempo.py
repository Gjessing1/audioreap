"""The tempo of a track, from audio made for it: beats where we know they are."""
from __future__ import annotations

import shutil
import wave
from pathlib import Path

import numpy as np
import pytest

from service.library import tempo
from service.library.tagger import read_tags, write_tags

RATE = 11025


def beats(bpm: float, seconds: int = 60) -> np.ndarray:
    """A drum on every beat and a hi-hat between them, over a quiet tone."""
    rng = np.random.default_rng(1)
    t = np.arange(seconds * RATE) / RATE
    out = 0.05 * np.sin(2 * np.pi * 220 * t)
    length = int(0.08 * RATE)
    fade = np.exp(-np.arange(length) / (0.02 * RATE))
    drum = np.sin(2 * np.pi * 80 * np.arange(length) / RATE) * fade
    hat = 0.2 * rng.normal(size=length) * fade
    for n in range(int(seconds * bpm / 60 * 2) - 1):
        at = int(n * 30 / bpm * RATE)
        out[at:at + length] += (hat if n % 2 else drum)[:len(out) - at]
    return out.astype(np.float32)


@pytest.mark.parametrize("bpm", [85, 100, 120, 128, 143, 160])
def test_the_beats_are_counted(bpm: int) -> None:
    found = tempo.estimate(beats(bpm))
    assert found is not None and abs(found - bpm) <= 1


@pytest.mark.parametrize("samples", [
    np.zeros(60 * RATE, dtype=np.float32),
    np.random.default_rng(2).normal(size=60 * RATE).astype(np.float32),
    beats(120, seconds=5),
], ids=["silence", "noise", "too short"])
def test_without_a_clear_beat_there_is_no_number(samples: np.ndarray) -> None:
    assert tempo.estimate(samples) is None


@pytest.fixture
def track(tmp_path: Path) -> Path:
    path = tmp_path / "track.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes((beats(120) / 1.5 * 32767).astype("<i2").tobytes())
    return path


@pytest.mark.requires_ffmpeg
def test_a_file_gets_the_same_number_every_time_and_keeps_its_other_tags(track: Path, tmp_path: Path) -> None:
    again = shutil.copy(track, tmp_path / "again.wav")
    write_tags(track, title="Kept")
    assert tempo.tag(track) == tempo.tag(Path(again)) == 120
    tags = read_tags(track)
    assert tags is not None and (tags.bpm, tags.title) == (120, "Kept")


def test_a_number_that_is_there_already_stays(track: Path) -> None:
    write_tags(track, bpm=61)
    assert tempo.tag(track) == 61


def test_a_file_that_cannot_be_read_is_no_reason_to_fail(tmp_path: Path) -> None:
    broken = tmp_path / "broken.ogg"
    broken.write_bytes(b"not audio")
    assert tempo.tag(broken) is None
    assert tempo.tag(tmp_path / "gone.ogg") is None
