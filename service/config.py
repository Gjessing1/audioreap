from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AUDIOREAP_", env_file=".env", extra="ignore")

    # Paths
    music_dir: Path = Path("/music")
    data_dir: Path = Path("/data")
    cache_dir: Path = Path("/cache")
    tmp_acquire_dir: Path = Path("/tmp-acquire")

    # Database
    db_url: str = "sqlite+aiosqlite:////data/audioreap.db"

    # Redis / arq
    redis_url: str = "redis://redis:6379"

    # Navidrome
    navidrome_url: str = "http://navidrome:4533"
    navidrome_user: str = "admin"
    navidrome_password: str = ""

    # Worker
    worker_concurrency: int = 2
    # arq queue poll interval (seconds). arq busy-polls Redis for due jobs every
    # poll_delay; the default 0.5s is ~2 zrangebyscore/sec forever and dominates
    # idle Redis CPU. Downloads are not latency-sensitive to sub-second pickup, so
    # a longer delay trades a little job-start latency for much lower idle load.
    worker_poll_delay_seconds: float = 2.0

    # Auth (optional — leave empty to rely on a reverse proxy for auth)
    ui_username: str = ""
    ui_password: str = ""

    # JSON API for other apps (/api/v1, docs/API.md). Callers sign in with their own
    # Navidrome account, which this server checks against Navidrome. Comma-separated
    # usernames that may use it; empty = only `navidrome_user`, so service accounts
    # that exist in Navidrome for other reasons never gain access by accident.
    api_users: str = ""

    # Spotify (optional — enables Spotify playlist resolution)
    spotify_client_id: str = ""
    spotify_client_secret: str = ""

    # Logging
    log_format: str = "pretty"  # "json" in prod

    # AcoustID (optional — enables fingerprint-based MB matching)
    acoustid_api_key: str = ""

    # Staging (tracks below threshold land here for review before Navidrome sees them)
    staging_dir: Path = Path("/music-staging")
    # Unused since the review gate became universal (every track stops at
    # needs_review regardless of score). Kept so an existing env var stays
    # harmless; not exposed in Settings.
    staging_quality_threshold: float = 0.40

    # Quality review
    min_bitrate_kbps: int = 128  # Tracks below this are flagged as low quality

    # Acquisition preferences
    prefer_explicit: bool = True  # Rank explicit versions above clean when searching

    # What the per-track ARTIST tag says on a various-artists compilation.
    # ALBUMARTIST is always "Various Artists"; this decides whether every
    # PERFORMER also becomes its own artist entry in Navidrome — a 20-track
    # "Now That's What I Call Music" otherwise adds 20 one-track artists.
    #   "append_to_title" — ARTIST = "Various Artists" and the performer moves
    #                       into the title: "Silent Night (Mahalia Jackson)".
    #                       One artist entry, performer still visible.
    #   "album_artist"    — ARTIST = "Various Artists", title untouched. Cleanest
    #                       artist list, but no client can show who performs.
    #   "keep"            — every performer stays in ARTIST, and becomes its own
    #                       artist entry.
    # The replaced credit always survives in ORIGINALARTIST, so any mode is
    # reversible from the file alone.
    compilation_artist_mode: str = "append_to_title"

    # Private library — a folder inside /music that Navidrome mounts as a second
    # library granted only to its owner (the main library skips it via
    # /music/.ndignore). Empty = off: everything lands in the shared library.
    # One plain folder name that does not start with "." (the scanner skips
    # dot-directories). See service/library/visibility.py.
    private_subdir: str = ""

    # Lyrics — fetch synced/plain lyrics from LRCLIB (free, no key) and write a
    # .lrc sidecar next to each track on approval. Navidrome reads these natively.
    lyrics_enabled: bool = True

    # How fast to fetch from YouTube (acquisition/ratelimit.py). Slow on purpose: an album at
    # one track every 6 s was enough for the "not a bot" check (2026-12-26). The spacing grows
    # and everything pauses when YouTube refuses; each new pause is twice as long. The address
    # we do this from hardly ever changes, so a ban would stay.
    ytdlp_rate_limit_enabled: bool = True
    ytdlp_min_download_interval_seconds: float = 30.0   # between the starts of two downloads
    ytdlp_max_download_interval_seconds: float = 300.0  # the most that spacing may grow to
    ytdlp_rate_cooldown_seconds: float = 600.0          # first pause after HTTP 429 or 403
    ytdlp_block_cooldown_seconds: float = 3600.0        # first pause after the bot check

    # Optional YouTube auth, for age-restricted videos. No way around a block: YouTube then
    # knows whose downloads they are, and can suspend the account. These make yt-dlp's
    # requests look authenticated. All blank by default = anonymous access.
    ytdlp_cookies_file: str = ""     # path to a Netscape cookies.txt mounted into the container
    ytdlp_player_client: str = ""    # yt-dlp youtube player_client, comma-sep (e.g. "web_safari,web")
    ytdlp_po_token: str = ""         # yt-dlp youtube po_token(s), comma-sep (e.g. "web.gvs+XXXX")

    # Auto-rescan interval (0 = disabled)
    rescan_interval_minutes: int = 0

    # Daily "fix file tags" sweep: rewrite album/albumartist/year + canonical
    # MUSICBRAINZ_ALBUMID across every album so Navidrome doesn't fragment them.
    # Opt-in; runs once a day (see worker cron). Off by default.
    auto_fix_tags_enabled: bool = False

    # Android app — where `scripts/publish-android.sh` drops the signed APK and
    # its version.json. Served by /api/app/{version,download} so an installed APK
    # can find its own update, and so the first install has somewhere to download
    # from. Under /data, which is a persistent bind mount the release script can
    # write to from the host; nothing is served when the directory is empty.
    android_app_dir: Path = Path("/data/app")

    # Algorithm versions — increment to trigger migrations
    id_algorithm_version: int = 1
    normalize_version: int = 1
    layout_version: int = 2


settings = Settings()


def overrides_file() -> Path:
    """What the Settings pages save, for both the web app and the worker."""
    return settings.data_dir / "config_overrides.json"


# Keys that the config UI may override (must match Settings field names).
# staging_quality_threshold is deliberately absent: the universal review gate
# replaced score-based staging, so the knob no longer influences anything and
# showing it in Settings only promised behaviour that never happens.
CONFIG_EDITABLE_KEYS = (
    "min_bitrate_kbps",
    "prefer_explicit",
    "lyrics_enabled",
    "worker_concurrency",
    "rescan_interval_minutes",
    "auto_fix_tags_enabled",
    "compilation_artist_mode",
)

# Accepted values for `compilation_artist_mode`, best-first. Anything else is a
# typo in an env var or a hand-edited overrides file, and must not silently
# choose a different tagging policy — see `compilation_artist_mode()`.
COMPILATION_ARTIST_MODES = ("append_to_title", "album_artist", "keep")


def compilation_artist_mode() -> str:
    """The validated compilation ARTIST policy (see the Settings field above).

    `load_config_overrides` writes straight onto the settings object without
    pydantic validation, and the env var is free text, so an unrecognised value
    falls back to the shipped default rather than quietly reverting to "keep".
    """
    mode = str(getattr(settings, "compilation_artist_mode", "") or "").strip().lower()
    if mode in COMPILATION_ARTIST_MODES:
        return mode
    return str(Settings.model_fields["compilation_artist_mode"].default)


def config_defaults() -> dict:
    """The value each editable key ships with, straight off the model fields.

    What a reset goes back to, so it stays right when a default is ever retuned.
    """
    return {key: Settings.model_fields[key].default for key in CONFIG_EDITABLE_KEYS}


def read_config_overrides() -> dict:
    """Overrides currently persisted by the Settings UI ({} when none/unreadable)."""
    import json
    try:
        stored = json.loads(overrides_file().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(stored, dict):
        return {}
    return {k: v for k, v in stored.items() if k in CONFIG_EDITABLE_KEYS}


def load_config_overrides() -> None:
    """Apply /data/config_overrides.json on top of the singleton settings object.

    Called once at startup after migrations. Changes take effect without
    editing the .env file; a process restart is still required.
    """
    import json
    if not overrides_file().exists():
        return
    try:
        overrides = json.loads(overrides_file().read_text())
        for key, value in overrides.items():
            if key in CONFIG_EDITABLE_KEYS and hasattr(settings, key):
                field_type = type(getattr(settings, key))
                try:
                    setattr(settings, key, field_type(value))
                except Exception:
                    pass
    except Exception:
        pass


def save_config_overrides(changes: dict) -> None:
    """Add changes to /data/config_overrides.json and apply them.

    Replaced in one step: the worker reads the file every minute, and half a file would
    have it go on with old values. Nothing here waits, so two settings saved at the same
    moment both end up in it.
    """
    import json
    stored = read_config_overrides()
    stored.update({key: value for key, value in changes.items() if key in CONFIG_EDITABLE_KEYS})
    path = overrides_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(stored, indent=2))
    tmp.replace(path)
    load_config_overrides()
