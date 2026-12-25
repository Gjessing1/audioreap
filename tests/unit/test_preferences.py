"""The catalogue behind Settings: wording, checking and finding a setting."""
from __future__ import annotations

import json

import pytest

from service import config
from service.api import preferences
from service.api.preferences import PREFERENCES, PREFERENCES_BY_KEY, search
from service.config import CONFIG_EDITABLE_KEYS, settings


def test_every_setting_that_can_be_saved_has_its_place() -> None:
    assert {p.key for p in PREFERENCES} == set(CONFIG_EDITABLE_KEYS)
    assert {p.page for p in PREFERENCES} <= set(preferences.PAGES_BY_KEY)
    # A page of rows, not of paragraphs.
    assert all(len(p.summary) <= 60 for p in PREFERENCES)
    assert set(preferences.MORE) <= {(p.page, p.section) for p in PREFERENCES}


@pytest.mark.parametrize(("key", "value", "shown"), [
    ("rescan_interval_minutes", 0, "Off"), ("rescan_interval_minutes", 1440, "Daily"),
    ("rescan_interval_minutes", 60, "Hourly"), ("rescan_interval_minutes", 120, "Every 2 hours"),
    ("rescan_interval_minutes", 45, "Every 45 minutes"), ("min_bitrate_kbps", 160, "160 kbps"),
    ("min_bitrate_kbps", 0, "Off"), ("worker_concurrency", 6, "6"), ("lyrics_enabled", True, "On"),
])
def test_values_are_said_in_words(key: str, value: object, shown: str) -> None:
    assert PREFERENCES_BY_KEY[key].describe(value) == shown


def test_what_is_sent_is_checked() -> None:
    scan, artists = PREFERENCES_BY_KEY["rescan_interval_minutes"], PREFERENCES_BY_KEY["compilation_artist_mode"]
    assert scan.parse("1440") == 1440 and scan.parse("custom", "90") == 90
    assert artists.parse("keep") == "keep"
    assert PREFERENCES_BY_KEY["lyrics_enabled"].parse("false") is False
    for pref, value, custom in ((scan, "custom", ""), (scan, "custom", "-1"), (scan, "custom", "9999"),
                                (scan, "custom", "1.5"), (artists, "custom", "keep"), (artists, "else", ""),
                                (PREFERENCES_BY_KEY["lyrics_enabled"], "maybe", "")):
        with pytest.raises(ValueError):
            pref.parse(value, custom)


@pytest.mark.parametrize(("query", "first"), [
    ("replaygain", "Loudness"), ("dark", "Theme"), ("cookies", "YouTube sign-in"), ("yt-dlp", "Download engine"),
    ("parallel", "Concurrent downloads"), ("push", "Download notifications"), ("kbps", "Minimum bitrate"),
    ("disk", "Storage"), ("Fetch LYR", "Fetch lyrics"), ("apk", "App version"),
])
def test_search_knows_other_words(query: str, first: str) -> None:
    assert search(query)[0].title == first


def test_search_leads_to_the_setting_and_not_only_its_page() -> None:
    assert search("bitrate")[0].url == "/settings/library#set-min_bitrate_kbps"
    assert search("") == [] and search("  ") == [] and search("zzzz") == []


def test_saving_one_setting_keeps_the_others(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    for key in ("min_bitrate_kbps", "lyrics_enabled"):
        monkeypatch.setattr(settings, key, getattr(settings, key))
    config.save_config_overrides({"min_bitrate_kbps": 192})
    config.save_config_overrides({"lyrics_enabled": False})
    assert json.loads((tmp_path / "config_overrides.json").read_text()) == {
        "min_bitrate_kbps": 192, "lyrics_enabled": False}
    assert settings.min_bitrate_kbps == 192 and settings.lyrics_enabled is False
    assert [p.name for p in tmp_path.iterdir()] == ["config_overrides.json"]


def test_the_worker_uses_the_saved_number_of_downloads(tmp_path) -> None:
    """It is read when the worker starts, so it has to be there before the class is made."""
    import os
    import subprocess
    import sys

    (tmp_path / "config_overrides.json").write_text('{"worker_concurrency": 5}')
    said = subprocess.run(
        [sys.executable, "-c", "from service.worker import WorkerSettings; print(WorkerSettings.max_jobs)"],
        env={**os.environ, "AUDIOREAP_DATA_DIR": str(tmp_path)}, capture_output=True, text=True, timeout=60)
    assert said.stdout.strip().endswith("5"), said.stderr
