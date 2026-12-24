from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Artist(Base):
    __tablename__ = "artists"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    sort_name: Mapped[str | None] = mapped_column(String, nullable=True)
    musicbrainz_artist_id: Mapped[str | None] = mapped_column(String, nullable=True)
    id_algorithm_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    normalize_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    albums: Mapped[list["Album"]] = relationship(back_populates="artist")
    tracks: Mapped[list["Track"]] = relationship(back_populates="artist")


class Album(Base):
    __tablename__ = "albums"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    track_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    musicbrainz_release_id: Mapped[str | None] = mapped_column(String, nullable=True)
    mb_release_group_id: Mapped[str | None] = mapped_column(String, nullable=True)
    artist_id: Mapped[str] = mapped_column(String, ForeignKey("artists.id"), nullable=False)
    id_algorithm_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    artist: Mapped["Artist"] = relationship(back_populates="albums")
    tracks: Mapped[list["Track"]] = relationship(back_populates="album")


class Track(Base):
    __tablename__ = "tracks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    artist_id: Mapped[str] = mapped_column(String, ForeignKey("artists.id"), nullable=False)
    album_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("albums.id"), nullable=True
    )
    # Raw per-file ARTIST tag, scanner-populated. The artist relationship above is
    # keyed on ALBUMARTIST, so a track credited to a guest performer under another
    # artist's album is invisible without this column (Symfonium reads ARTIST directly).
    artist_credit: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    track_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    disc_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    musicbrainz_recording_id: Mapped[str | None] = mapped_column(String, nullable=True)
    genre: Mapped[str | None] = mapped_column(String, nullable=True)
    tag_quality_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    quality_suppressed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    bitrate_suppressed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    id_algorithm_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    normalize_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    artist: Mapped["Artist"] = relationship(back_populates="tracks")
    album: Mapped["Album | None"] = relationship(back_populates="tracks")
    file: Mapped["TrackFile | None"] = relationship(back_populates="track", uselist=False)


class TrackFile(Base):
    __tablename__ = "track_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    track_id: Mapped[str] = mapped_column(String, ForeignKey("tracks.id"), nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    codec: Mapped[str] = mapped_column(String, nullable=False)
    container: Mapped[str] = mapped_column(String, nullable=False)
    bitrate_kbps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sample_rate_hz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    provider_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    source_url: Mapped[str | None] = mapped_column(String, nullable=True)
    has_cover_art: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    file_mtime: Mapped[float | None] = mapped_column(Float, nullable=True)
    layout_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    track: Mapped["Track"] = relationship(back_populates="file")


class ImportSession(Base):
    """Records user acquisition intent for a batch of tracks (album, playlist, or single).

    Persists the 'why' behind a group of child jobs — which release group the user
    selected, whether album grouping is strict, and the original source reference.
    Every child AcquisitionJobRow FK-links back here via import_session_id.
    """
    __tablename__ = "import_sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    session_type: Mapped[str] = mapped_column(String, nullable=False)  # "album" | "playlist" | "track"
    user_intent: Mapped[str | None] = mapped_column(String, nullable=True)  # "discography" | "album" | "track"
    strict_album_mode: Mapped[bool] = mapped_column(Integer, nullable=False, default=False)
    target_release_group: Mapped[str | None] = mapped_column(String, nullable=True)  # MB release group MBID
    target_release: Mapped[str | None] = mapped_column(String, nullable=True)        # MB release MBID
    source_playlist_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("playlist_imports.id"), nullable=True
    )
    album_job_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("album_acquisition_jobs.id"), nullable=True
    )
    title: Mapped[str | None] = mapped_column(String, nullable=True)    # human label (album title, playlist name)
    artist: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AlbumAcquisitionJob(Base):
    __tablename__ = "album_acquisition_jobs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    album_ref: Mapped[str] = mapped_column(String, nullable=False)
    album_title: Mapped[str | None] = mapped_column(String, nullable=True)
    album_artist: Mapped[str | None] = mapped_column(String, nullable=True)
    track_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(String, nullable=False, default="queued")
    policy: Mapped[str] = mapped_column(String, nullable=False, default="partial_ok")
    query: Mapped[str | None] = mapped_column(String, nullable=True)
    candidate_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The Navidrome user who asked through the JSON API; NULL when it was this web UI.
    requested_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AcquisitionJobRow(Base):
    __tablename__ = "acquisition_jobs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    track_id: Mapped[str | None] = mapped_column(String, nullable=True)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    provider_ref: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="queued")
    failure_class: Mapped[str | None] = mapped_column(String, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress: Mapped[float | None] = mapped_column(Float, nullable=True)
    query: Mapped[str | None] = mapped_column(String, nullable=True)
    candidate_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    album_job_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("album_acquisition_jobs.id"), nullable=True
    )
    playlist_import_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("playlist_imports.id"), nullable=True
    )
    staging_path: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Acquisition provenance
    import_session_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("import_sessions.id"), nullable=True, index=True
    )
    acquired_from_release_group: Mapped[str | None] = mapped_column(String, nullable=True)
    acquired_from_release: Mapped[str | None] = mapped_column(String, nullable=True)
    # As on the album job. The tracks of an album don't repeat it: see
    # library/replacements.py::from_player.
    requested_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class PlaylistImport(Base):
    __tablename__ = "playlist_imports"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    url: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # "youtube", "youtube_music", "spotify"
    track_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enqueued_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owned_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String, nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ReplacementRequest(Base):
    """A library track somebody marked in the player as the wrong version.

    Only a note to self: nothing is downloaded until a source is picked in the Jobs
    page. The row is deleted once the replacement is in the library, or when it is
    dismissed, so every row here is still to be dealt with.
    """
    __tablename__ = "replacement_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # Navidrome's id, so the player can tell which of its songs are marked.
    song_id: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)
    # The player's words for the song. Our own row is found from them, because a
    # retag or a rescan can give the track another id.
    title: Mapped[str] = mapped_column(String, nullable=False)
    artist: Mapped[str] = mapped_column(String, nullable=False)
    album: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    track_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_by: Mapped[str] = mapped_column(String, nullable=False)
    # The download that is to replace it. When that fails, the request is open again.
    job_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class RejectedId(Base):
    __tablename__ = "rejected_ids"

    internal_id: Mapped[str] = mapped_column(String, primary_key=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class DeletedTrack(Base):
    """Tombstone row written when a user explicitly deletes a track.

    The scanner checks this table to avoid re-indexing a file that was
    intentionally removed. prevent_reimport=True additionally blocks the
    track from being re-downloaded via acquisition.
    """
    __tablename__ = "deleted_tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mb_recording_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    file_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    track_title: Mapped[str | None] = mapped_column(String, nullable=True)
    track_artist: Mapped[str | None] = mapped_column(String, nullable=True)
    prevent_reimport: Mapped[bool] = mapped_column(Integer, nullable=False, default=False)
    deleted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class PushDevice(Base):
    """A phone that asks this server what it has missed while audioreap was closed.

    The APK's background check runs in a broadcast receiver woken by an alarm — outside
    the WebView, so it carries none of the browser's session. It presents a credential of
    its own instead: a secret minted by the already-authenticated web UI and handed to
    the shell over the Capacitor bridge (see service/push/devices.py).

    Only the SHA-256 is kept. The plaintext is returned exactly once and is
    unrecoverable afterwards, so a leaked database backup leaks no live credential.
    """
    __tablename__ = "push_devices"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)
    # "android" today; a column rather than an assumption so a second shell needs no
    # new table.
    platform: Mapped[str] = mapped_column(String, nullable=False, default="android")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # The cursor: the newest event this device has already been handed. Everything
    # after it is what it is still owed a notification for.
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
