"""Word timing: LRCLIB's lyricsfile → Enhanced LRC, and adding it to a sidecar."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from service.acquisition import jobs
from service.metadata import lyrics
from service.metadata.lyrics import (
    LyricsResult,
    fit_word_timing,
    has_word_marks,
    lyricsfile_to_lrc,
    shift_lrc,
)

LYRICSFILE = """
version: '1.0'
metadata: {title: Song, artist: Artist}
lines:
  - text: 'Second line'
    start_ms: 63000
    end_ms: 65000
  - text: 'Hello world'
    start_ms: 1200
    end_ms: 2800
    words:
      - {text: 'Hello ', start_ms: 1200, end_ms: 1900}
      - {text: 'world', start_ms: 1900, end_ms: 2800}
"""
WORDS = "[00:01.200]<00:01.200>Hello <00:01.900>world<00:02.800>\n[01:03.000]Second line"


def test_lyricsfile_becomes_enhanced_lrc() -> None:
    assert lyricsfile_to_lrc(LYRICSFILE) == WORDS


def test_words_that_yaml_reads_as_booleans() -> None:
    raw = LYRICSFILE.replace("text: 'world'", "text: on")
    assert "<00:01.900>on<00:02.800>" in (lyricsfile_to_lrc(raw) or "")


@pytest.mark.parametrize("raw", [
    "",
    "just text",
    "lines: [unclosed",
    LYRICSFILE.replace("'1.0'", "'2.0'"),
    LYRICSFILE.replace("start_ms: 1200", "start: 1200"),
    "version: '1.0'\nlines:\n  - {text: No words, start_ms: 10}",
])
def test_unknown_or_wordless_lyricsfile_is_ignored(raw: str) -> None:
    assert lyricsfile_to_lrc(raw) is None


def test_parse_prefers_words_and_falls_back_to_lines() -> None:
    record = {"syncedLyrics": "[00:01.20] Hello world", "plainLyrics": "Hello world"}
    with_words = lyrics._parse({**record, "lyricsfile": LYRICSFILE})
    without = lyrics._parse({**record, "lyricsfile": None})
    assert with_words is not None and with_words.synced == WORDS
    assert without is not None and without.synced == "[00:01.20] Hello world"


def test_shift_moves_word_marks_with_their_line() -> None:
    assert shift_lrc("[00:01.20]<00:01.20>Hello <00:01.90>world", 1.0) == (
        "[00:02.20]<00:02.20>Hello <00:02.90>world"
    )


def test_fit_replaces_the_same_lyrics() -> None:
    assert fit_word_timing("[00:01.20] Hello World\n[01:03.00] Second line", WORDS) == WORDS


def test_fit_keeps_an_adjusted_sync() -> None:
    fitted = fit_word_timing("[00:03.20] Hello world\n[01:05.00] Second line", WORDS)
    assert fitted == shift_lrc(WORDS, 2.0)


@pytest.mark.parametrize("current", [
    "[00:01.20] Hello there\n[01:03.00] Second line",  # corrected by hand
    "[00:01.20] Hello world\n[01:20.00] Second line",  # another recording
    "Hello world\nSecond line",
])
def test_fit_leaves_other_lyrics_alone(current: str) -> None:
    assert fit_word_timing(current, WORDS) is None


def test_job_only_rewrites_line_timed_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecars = {
        "lines": "[00:01.20] Hello world\n[01:03.00] Second line",
        "edited": "[00:01.20] Something else\n[01:03.00] Entirely",
        "words": WORDS + "\n",
        "plain": "Hello world\nSecond line",
    }
    tracks = []
    for name in [*sidecars, "missing"]:
        audio = tmp_path / f"{name}.flac"
        audio.touch()
        if name in sidecars:
            audio.with_suffix(".lrc").write_text(sidecars[name], encoding="utf-8")
        tracks.append(SimpleNamespace(
            file=SimpleNamespace(path=str(audio)), title=name, duration_seconds=70,
            artist=SimpleNamespace(name="Artist"),
        ))
    session = AsyncMock()
    rows = MagicMock()
    rows.unique.return_value.scalars.return_value.all.return_value = tracks
    session.execute.return_value = rows
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    fetch = AsyncMock(return_value=LyricsResult(synced=WORDS, plain=None))
    monkeypatch.setattr(lyrics, "fetch_lyrics", fetch)
    monkeypatch.setattr(jobs.asyncio, "sleep", AsyncMock())

    asyncio.run(jobs.fetch_missing_lyrics({"session_factory": factory}, add_word_timing=True))

    assert [call.kwargs["title"] for call in fetch.await_args_list] == ["lines", "edited"]
    assert all(call.kwargs["cache_dir"] is None for call in fetch.await_args_list)
    after = {n: (tmp_path / f"{n}.lrc").read_text(encoding="utf-8") for n in sidecars}
    assert after == {**sidecars, "lines": WORDS}
    assert has_word_marks(after["lines"])
    assert not (tmp_path / "missing.lrc").exists()
