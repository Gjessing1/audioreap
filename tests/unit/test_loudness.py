"""Counting how much of the library is measured, without reading every file every time."""
from pathlib import Path

import pytest

from service.config import settings
from service.library import loudness
from service.library.tagger import has_loudness


@pytest.fixture
def files(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "cache_dir", tmp_path / "cache")
    paths = [tmp_path / f"{name}.ogg" for name in ("a", "b", "c")]
    for path in paths:
        path.write_bytes(b"x")
    read: list[str] = []

    def look(path: Path) -> bool:
        read.append(path.stem)
        return path.stem != "c"
    monkeypatch.setattr(loudness, "has_loudness", look)
    return [str(p) for p in paths], read


def test_only_what_changed_is_read_again(files) -> None:
    paths, read = files
    assert loudness.coverage(paths) == (2, 3) and read == ["a", "b", "c"]
    read.clear()
    assert loudness.coverage(paths) == (2, 3) and read == []
    import os
    os.utime(paths[1], (1, 1))
    Path(paths[0]).unlink()     # gone from disk is not "not measured"
    assert loudness.coverage(paths) == (1, 2) and read == ["b"]


def test_a_large_library_is_counted_in_turns(files) -> None:
    paths, read = files
    assert loudness.coverage(paths, budget=-1) is None and read == []
    assert loudness.coverage(paths) == (2, 3)


def test_a_damaged_file_is_not_measured(tmp_path) -> None:
    (tmp_path / "bad.flac").write_bytes(b"not audio")
    assert has_loudness(tmp_path / "bad.flac") is False
