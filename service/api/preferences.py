"""What can be set, where it is, and how it is worded: the catalogue behind Settings.

The pages, the dialogs, what a request may save and the search all read this, so a new
setting is one entry here (and its key in ``config.CONFIG_EDITABLE_KEYS``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from service.config import config_defaults, settings
from service.core.normalize import normalize


@dataclass(frozen=True)
class Page:
    key: str            # also its address: /settings/<key>
    group: str          # the heading it is listed under
    title: str
    about: str          # what is in it, in a few words
    terms: str = ""     # other words people look for it by


PAGES: tuple[Page, ...] = (
    Page("appearance", "General", "Appearance", "Theme", "look display"),
    Page("notifications", "General", "Notifications", "Download notifications", "alerts messages"),
    Page("downloads", "Music", "Downloads", "Versions and concurrent downloads", "acquire queue"),
    Page("library", "Music", "Library settings", "Metadata, automation and audio quality", "music collection tags files lyrics scan"),
    Page("server", "System", "Server", "Status and download engine", "connection health system status"),
    Page("advanced", "System", "Advanced", "YouTube sign-in and configuration", "expert technical"),
    Page("about", "System", "About Audioreap", "Version and app updates", "information release"),
)
PAGES_BY_KEY = {p.key: p for p in PAGES}


@dataclass(frozen=True)
class Option:
    value: Any
    label: str
    detail: str = ""


@dataclass(frozen=True)
class Preference:
    """One of the server's settings. Without options it is a switch."""
    key: str
    page: str
    section: str
    title: str
    summary: str = ""                       # under the title; most need none
    options: tuple[Option, ...] = ()
    unit: str = ""                          # of a number: minutes | kbps | downloads
    limits: tuple[int, int] | None = None   # a number of your own is allowed between these
    note: str = ""                          # said in the dialog, before choosing
    terms: str = ""
    restart: bool = False                   # the worker only reads it when it starts

    @property
    def is_switch(self) -> bool:
        return not self.options

    def describe(self, value: Any) -> str:
        """The value as it is shown: "Daily", not "1440"."""
        if self.is_switch:
            return "On" if value else "Off"
        for option in self.options:
            if option.value == value:
                return option.label
        if self.unit == "minutes":
            return f"Every {value // 60} hours" if value % 60 == 0 else f"Every {value} minutes"
        return str(value) if self.unit == "downloads" else f"{value} {self.unit}".strip()

    def parse(self, value: str, custom: str = "") -> Any:
        """The submitted value, checked. Raises ValueError with something to show."""
        if self.is_switch:
            if value not in ("true", "false"):
                raise ValueError("Choose on or off.")
            return value == "true"
        for option in self.options:
            if str(option.value) == value:
                return option.value
        if self.limits is None:
            raise ValueError("Choose one of the options.")
        low, high = self.limits
        try:
            number = int(custom if value == "custom" else value)
        except ValueError:
            number = low - 1
        if not low <= number <= high:
            raise ValueError(f"Enter a whole number from {low} to {high}.")
        return number


PREFERENCES: tuple[Preference, ...] = (
    Preference(
        "prefer_explicit", "downloads", "Sources", "Prefer explicit versions",
        summary="Chosen over clean ones when both are found.",
        terms="clean censored uncensored version source"),
    Preference(
        "worker_concurrency", "downloads", "Queue", "Concurrent downloads",
        options=tuple(Option(n, str(n)) for n in (1, 2, 3, 4)), unit="downloads", limits=(1, 8),
        note="With more at once, YouTube is more likely to slow down or refuse downloads. "
             "A change takes effect the next time the server restarts.",
        terms="parallel simultaneous at once speed worker threads", restart=True),
    Preference(
        "compilation_artist_mode", "library", "Metadata", "Compilation artists",
        options=(
            Option("append_to_title", "Various Artists, performer in title",
                   "Silent Night (Mahalia Jackson)"),
            Option("album_artist", "Various Artists", "The performer is not shown in players"),
            Option("keep", "Performer", "Each performer is listed as an artist in your library"),
        ),
        note="Players list every performer as an artist, so one compilation can add twenty. This decides who is "
             "named on new downloads. The original credit is kept in the file, and music already in your "
             "library is not changed.",
        terms="various artists performer track artist tag soundtrack"),
    Preference(
        "lyrics_enabled", "library", "Metadata", "Fetch lyrics",
        summary="Saved in a file beside each new download.",
        terms="lrc lrclib synced karaoke words text"),
    Preference(
        "rescan_interval_minutes", "library", "Automation", "Automatic library scan",
        options=(Option(0, "Off"), Option(15, "Every 15 minutes"), Option(60, "Hourly"),
                 Option(360, "Every 6 hours"), Option(1440, "Daily")),
        unit="minutes", limits=(1, 1440),
        note="Finds files that were added or changed outside Audioreap. New downloads show up without it.",
        terms="rescan interval refresh index files schedule"),
    Preference(
        "auto_fix_tags_enabled", "library", "Automation", "Repair album metadata",
        summary="Updates tags in existing files nightly.",
        terms="fix tags daily split albums album artist year automatic"),
    Preference(
        "min_bitrate_kbps", "library", "Audio quality", "Minimum bitrate",
        options=(Option(0, "Off"), Option(128, "128 kbps"), Option(192, "192 kbps"),
                 Option(256, "256 kbps"), Option(320, "320 kbps")),
        unit="kbps", limits=(1, 1411),
        summary="For Library health only",
        note="Library health lists tracks below this. New downloads are not affected, and no track is deleted "
             "or replaced.",
        terms="quality low flag kbps sound"),
)
PREFERENCES_BY_KEY = {p.key: p for p in PREFERENCES}

def rows(page: str) -> list[dict[str, Any]]:
    """The page's sections with their settings, ready for a template."""
    sections: dict[str, list[dict[str, Any]]] = {}
    for pref in PREFERENCES:
        if pref.page == page:
            sections.setdefault(pref.section, []).append(row(pref))
    return [{"title": title, "rows": found} for title, found in sections.items()]


def row(pref: Preference, running: int | None = None) -> dict[str, Any]:
    value = getattr(settings, pref.key)
    default = config_defaults()[pref.key]
    known = pref.is_switch or any(option.value == value for option in pref.options)
    return {
        "pref": pref,
        "value": value,
        "shown": pref.describe(value),
        "default": default,
        "changed": value != default,
        "custom": not known,
        # Saved, and not in use yet.
        "waiting": pref.restart and running is not None and running != value,
    }


# ── Search ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Entry:
    """Something the search finds. ``url`` goes to the setting itself, not its page."""
    title: str
    url: str
    where: str
    terms: str = field(default="", repr=False)


_OTHERS = (
    Entry("Theme", "/settings/appearance#set-theme", "Appearance", "dark light mode night colours system"),
    Entry("Download notifications", "/settings/notifications#set-notifications", "Notifications",
          "push alerts notify finished phone android"),
    Entry("Navidrome", "/settings/server#set-navidrome", "Server", "connection music server subsonic status"),
    Entry("Download service", "/settings/server#set-downloads", "Server",
          "worker queue redis running status active jobs"),
    Entry("Storage", "/settings/server#set-storage", "Server", "disk space free"),
    Entry("Download engine", "/settings/server#task-ytdlp", "Server", "yt-dlp ytdlp update youtube failing"),
    Entry("YouTube sign-in", "/settings/advanced/youtube", "Advanced",
          "cookies age restricted login account credentials"),
    Entry("Configuration", "/settings/advanced/configuration", "Advanced",
          "environment variables folders paths api key reset defaults acoustid spotify rate limit"),
    Entry("App version", "/settings/about#set-app", "About Audioreap", "android apk update install download shell"),
    Entry("Server version", "/settings/about#set-version", "About Audioreap", "release number"),
    Entry("Scan library", "/library/maintenance#task-rescan", "Library, Maintenance", "rescan index refresh files"),
    Entry("Detect tempo", "/library/maintenance#task-tempo", "Library, Maintenance", "bpm beats per minute speed"),
    Entry("Loudness analysis", "/library/maintenance/loudness", "Library, Maintenance",
          "replaygain volume measure normalise normalize level"),
    Entry("Trash", "/library/trash", "Library, Maintenance", "deleted removed restore bin"),
    Entry("Library health", "/library/health", "Library", "duplicates missing covers split albums problems checks"),
)


def _entries() -> list[Entry]:
    found = [Entry(p.title, f"/settings/{p.key}", "Settings", f"{p.about} {p.terms}") for p in PAGES]
    for pref in PREFERENCES:
        words = [pref.terms, pref.summary, pref.note, *(f"{o.label} {o.detail}" for o in pref.options)]
        found.append(Entry(pref.title, f"/settings/{pref.page}#set-{pref.key}",
                           PAGES_BY_KEY[pref.page].title, " ".join(words)))
    return [*found, *_OTHERS]


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", normalize(text)))


def search(query: str) -> list[Entry]:
    """Settings that have every word, or the start of it. A match in the title comes first."""
    wanted = _plain(query).split()
    if not wanted:
        return []

    def starts(text: str) -> bool:
        words = _plain(text).split()
        return all(any(word.startswith(part) for word in words) for part in wanted)

    entries = _entries()
    named = [e for e in entries if starts(e.title)]
    return named + [e for e in entries if e not in named and starts(f"{e.title} {e.where} {e.terms}")]
