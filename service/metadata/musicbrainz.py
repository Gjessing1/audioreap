"""MusicBrainz lookup with on-disk JSON response cache.

Rate limiting is handled by musicbrainzngs internally (1 req/sec by default); retrying
is not, see ``_mb_call``.
Disk cache TTL is 60 days; a search that found nothing is always asked again. Pass
cache_dir=None to bypass cache (tests only).
The browse lookups also take ``max_age``: the JSON API serves a cached answer of any
age (ANY_AGE) and refreshes it in the background — see ``metadata/revalidate.py``.
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import math
import re
import socket
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import musicbrainzngs

from service.metadata.backoff import TransientError, call_with_backoff
from service.search.matcher import DEDUP_THRESHOLD, title_similarity, track_similarity

logger = logging.getLogger(__name__)

musicbrainzngs.set_useragent("audioreap", "0.1", "https://github.com/Gjessing1/audioreap")

# musicbrainzngs' urllib opener has no timeout parameter — a stalled MB (or
# AcoustID, which shares the same gap) connection would otherwise hang a worker
# thread forever. The process-wide default only applies to blocking sockets
# that don't set their own timeout (httpx, yt-dlp, asyncio all do), so in
# practice this covers exactly the libraries that can't be configured directly.
socket.setdefaulttimeout(30)

# musicbrainzngs retries by itself: up to 8 times, 2 to 14 s apart whatever Retry-After
# says, and holding the lock every other lookup waits for. On a busy evening one unlucky
# request kept all of them waiting for minutes. One attempt each; _mb_call does the rest.
musicbrainzngs.musicbrainz._safe_read = functools.partial(
    musicbrainzngs.musicbrainz._safe_read, max_retries=1
)

# MusicBrainz turns away a good part of all requests when it is busy, mostly asking for
# one second, so this many attempts is seconds then and a minute when it is really down.
_MB_RETRIES = 6

_CACHE_TTL = 60 * 86400  # what MusicBrainz knows about released music rarely changes
# How long a discography fetched halfway can be resumed: its offsets are wrong once
# MusicBrainz adds a release.
_PROGRESS_TTL = 86400
ANY_AGE = float("inf")  # max_age that accepts a cached answer however old it is


def _mb_transient(exc: Exception) -> bool:
    """Retryable musicbrainzngs failures: network errors and 429/5xx responses."""
    # Either class can carry the HTTP error, depending on the code.
    code = getattr(getattr(exc, "cause", None), "code", None)
    if isinstance(code, int):
        return code == 429 or code >= 500
    return isinstance(exc, musicbrainzngs.NetworkError)


def _mb_asked_delay(exc: Exception) -> float | None:
    """The seconds in MusicBrainz' ``Retry-After``, when it sent one."""
    headers = getattr(getattr(exc, "cause", None), "headers", None)
    try:
        return float(headers["Retry-After"])
    except (KeyError, TypeError, ValueError):
        return None  # none, or in HTTP-date form


def _mb_call(label, fn):
    """Run a musicbrainzngs call, waiting as long as MusicBrainz asks between attempts.

    The waiting happens outside musicbrainzngs, so other lookups go on meanwhile (each
    attempt still takes its turn at 1 req/s), and a momentary outage doesn't become a
    "no match" that callers cache.
    """
    return call_with_backoff(
        fn,
        is_transient=_mb_transient,
        asked_delay=_mb_asked_delay,
        retries=_MB_RETRIES,
        label=label,
    )


# MusicBrainz' special-purpose artist that every various-artists compilation is
# credited to. Recognising it is the strongest compilation signal there is.
VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
# The one album-artist name every compilation is filed under, whatever MB
# happens to credit the release to. Must stay in sync with the names
# `library.layout` routes into /music/Compilations/.
VARIOUS_ARTISTS_NAME = "Various Artists"

_VARIOUS_ARTISTS_NAMES = frozenset({"various artists", "various"})


@dataclass
class MBArtistCredit:
    """One MusicBrainz artist credit, resolved out of its raw array form.

    MB hands a credit back as an ARRAY of parts glued together by free-text join
    phrases: ``[Bjørn Eidsvåg]" med "[Lisa Nilsson]``. Flattening that straight
    into an ARTIST tag invents an artist that does not exist, and Navidrome then
    lists it separately from the real Bjørn Eidsvåg — one album, five artists.

    Keeping both halves lets each tag get the right one: ``full`` is the honest
    per-track credit, ``primary``/``primary_id`` are what ALBUMARTIST and the
    artist-identity tags must use so a guest never fragments the library.
    """

    full: str = ""             # "Bjørn Eidsvåg med Lisa Nilsson"
    primary: str = ""          # "Bjørn Eidsvåg"
    primary_id: str | None = None
    primary_sort: str | None = None
    guests: str = ""           # "Lisa Nilsson" — the names alone, no join phrase

    @property
    def has_guest(self) -> bool:
        return bool(self.guests)

    @property
    def is_various_artists(self) -> bool:
        return (
            self.primary_id == VARIOUS_ARTISTS_MBID
            or self.primary.strip().lower() in _VARIOUS_ARTISTS_NAMES
        )


def parse_artist_credit(credits: object) -> MBArtistCredit:
    """Resolve a raw musicbrainzngs ``artist-credit`` list.

    The list interleaves ``{"artist": {...}}`` dicts with bare join-phrase
    strings — ``[{artist: Calvin Harris}, " & ", {artist: Dua Lipa}]`` — though
    some responses carry the phrase as a ``joinphrase`` key instead; both are
    handled. Anything unparseable degrades to an empty credit rather than raising.
    """
    out = MBArtistCredit()
    if not isinstance(credits, list) or not credits:
        return out

    parts: list[str] = []
    name_at: list[int] = []  # indices in `parts` that are names, not join phrases
    for entry in credits:
        if isinstance(entry, str):
            parts.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        artist = entry.get("artist")
        artist = artist if isinstance(artist, dict) else {}
        # A credit may override the artist's display name ("credited as"), which
        # is the whole point of MB's credit field — prefer it over the canonical
        # name for the flattened phrase.
        name = str(entry.get("name") or artist.get("name") or "").strip()
        if not name:
            continue
        if not name_at:
            out.primary = name
            out.primary_id = str(artist.get("id") or "") or None
            sort_name = str(artist.get("sort-name") or "").strip()
            if sort_name and sort_name != name:
                out.primary_sort = sort_name
        name_at.append(len(parts))
        parts.append(name)
        join = entry.get("joinphrase")
        if isinstance(join, str) and join:
            parts.append(join)

    out.full = "".join(parts).strip()
    if len(name_at) > 1:
        # From the second name onward — the guests alone, without the leading
        # join phrase. MB's phrases are free text and language-specific ("med",
        # "&", "feat."), so callers render their own instead of echoing it.
        out.guests = "".join(parts[name_at[1]:]).strip(" ,&")
    return out


@dataclass
class MBArtist:
    artist_id: str
    name: str
    disambiguation: str | None
    score: float
    tags: list[str] = field(default_factory=list)  # top genre/folksonomy tags, most-used first


@dataclass
class MBReleaseGroup:
    release_group_id: str
    title: str
    year: int | None
    release_type: str  # "Album", "EP", "Single", "Live", "Compilation", etc.
    # False for bootlegs, which MusicBrainz lists next to an artist's own releases.
    # It says so for albums and EPs only; everything else is taken to be official.
    official: bool = True


@dataclass
class MBReleaseGroupMatch:
    """One release-group search hit (richer than MBReleaseGroup: carries the
    credited artist and disambiguation for display in link-search results)."""
    release_group_id: str
    title: str
    artist: str
    release_type: str
    year: str  # "" when MB has no first-release-date
    disambiguation: str
    artist_credit: str = ""


@dataclass
class MBRecording:
    recording_id: str
    title: str
    artist: str
    album: str | None
    year: int | None
    track_number: int | None
    score: float
    release_id: str | None = None           # first release's MB release MBID (for CAA artwork)
    artist_id: str | None = None            # MB artist MBID (for MUSICBRAINZ_ARTISTID tag)
    artist_sort: str | None = None          # e.g. "Beatles, The" (for ARTISTSORT tag)
    original_year: int | None = None        # first-ever release year (for ORIGINALDATE tag)
    release_group_id: str | None = None     # MB release group MBID (for genre lookup)
    isrc: str | None = None                 # International Standard Recording Code
    duration_seconds: int | None = None     # recording length from MB (for duration weighting)
    # Full credit as MB flattens it ("Calvin Harris & Dua Lipa"). `artist` stays
    # the PRIMARY credit alone so matching and ALBUMARTIST never see a guest;
    # this keeps the guest recoverable for the ORIGINALARTIST tag.
    artist_credit: str | None = None
    # The guests alone ("Dua Lipa"), for the "(feat. …)" title suffix.
    artist_guests: str | None = None


def _cache_key(title: str, artist: str) -> str:
    payload = f"{title.lower()}|{artist.lower()}"
    return hashlib.sha1(payload.encode()).hexdigest()


def _cache_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / "musicbrainz" / f"{key}.json"


def _load_cache(
    cache_dir: Path, key: str, max_age: float = _CACHE_TTL
) -> dict[str, object] | None:
    path = _cache_path(cache_dir, key)
    if not path.exists():
        return None
    if time.time() - path.stat().st_mtime > max_age:
        return None
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    if _found_nothing(data):
        return None  # never in the way of trying again
    return data  # type: ignore[no-any-return]


def _found_nothing(data: dict[str, object]) -> bool:
    """True for the answer to a search that had no results."""
    return any(
        key in data and not data[key]
        for key in ("recording-list", "artist-list", "release-group-list")
    )


def _save_cache(cache_dir: Path, key: str, data: dict[str, object]) -> None:
    path = _cache_path(cache_dir, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Renamed into place: a background refresh may rewrite an entry being read.
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def _extract_year(release: dict[str, object]) -> int | None:
    date = str(release.get("date") or "")
    if date and len(date) >= 4:
        try:
            return int(date[:4])
        except ValueError:
            pass
    return None


def _parse_recording(rec: dict[str, object]) -> MBRecording:
    rid = str(rec.get("id", ""))
    title = str(rec.get("title", ""))
    score = int(rec.get("ext:score", 0)) / 100.0

    credit = parse_artist_credit(rec.get("artist-credit"))
    artist = credit.primary
    artist_id = credit.primary_id
    artist_sort = credit.primary_sort
    # Only worth carrying when it actually says more than the primary name.
    artist_credit = credit.full if credit.has_guest else None
    artist_guests = credit.guests or None

    album: str | None = None
    year: int | None = None
    original_year: int | None = None
    track_number: int | None = None
    release_id: str | None = None
    release_group_id: str | None = None

    isrc: str | None = None
    isrc_list = rec.get("isrc-list")
    if isinstance(isrc_list, list) and isrc_list:
        isrc = str(isrc_list[0])

    duration_seconds: int | None = None
    length_ms = rec.get("length")
    if length_ms:
        try:
            duration_seconds = int(int(length_ms) / 1000)
        except (ValueError, TypeError):
            pass

    releases = rec.get("release-list") or []
    if isinstance(releases, list) and releases:
        release = releases[0]
        if isinstance(release, dict):
            album = str(release.get("title") or "")
            year = _extract_year(release)
            release_id = str(release.get("id") or "") or None
            rg = release.get("release-group") or {}
            if isinstance(rg, dict):
                release_group_id = str(rg.get("id") or "") or None
                rg_date = str(rg.get("first-release-date") or "")
                if rg_date and len(rg_date) >= 4:
                    try:
                        original_year = int(rg_date[:4])
                    except ValueError:
                        pass
            medium_list = release.get("medium-list") or []
            if isinstance(medium_list, list) and medium_list:
                medium = medium_list[0]
                if isinstance(medium, dict):
                    track_list = medium.get("track-list") or []
                    if isinstance(track_list, list) and track_list:
                        track = track_list[0]
                        if isinstance(track, dict):
                            pos = track.get("position") or track.get("number")
                            if pos:
                                try:
                                    track_number = int(pos)
                                except (ValueError, TypeError):
                                    pass

    return MBRecording(
        recording_id=rid,
        title=title,
        artist=artist,
        album=album or None,
        year=year,
        track_number=track_number,
        score=score,
        release_id=release_id,
        artist_id=artist_id,
        artist_sort=artist_sort,
        original_year=original_year,
        release_group_id=release_group_id,
        isrc=isrc,
        duration_seconds=duration_seconds,
        artist_credit=artist_credit,
        artist_guests=artist_guests,
    )


def lookup_recording(
    title: str,
    artist: str,
    duration_seconds: int | None = None,
    cache_dir: Path | None = None,
    confidence_threshold: float = DEDUP_THRESHOLD,
    preferred_release_group: str | None = None,
) -> MBRecording | None:
    """Search MusicBrainz for a recording. Returns best match or None.

    Results are cached on disk. Pass cache_dir=None to skip disk cache (tests).
    When preferred_release_group is set, recordings in that group get a small
    boost so album-context searches prefer the expected release.
    """
    key = _cache_key(title, artist)

    raw: dict[str, object] | None = None
    if cache_dir is not None:
        raw = _load_cache(cache_dir, key)

    if raw is None:
        try:
            result = _mb_call("MB search_recordings", lambda: musicbrainzngs.search_recordings(
                recording=title,
                artistname=artist,
                limit=5,
            ))
            raw = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MusicBrainz lookup failed for %r / %r: %s", title, artist, exc)
            return None
    else:
        logger.debug("MB cache hit: %s", key)

    recordings = raw.get("recording-list") or []
    if not isinstance(recordings, list) or not recordings:
        return None

    best: MBRecording | None = None
    best_sim = 0.0
    for rec in recordings:
        if not isinstance(rec, dict):
            continue
        parsed = _parse_recording(rec)
        sim = track_similarity(
            title, artist, duration_seconds,
            parsed.title, parsed.artist, parsed.duration_seconds,
        )
        # Cohesion boost for recordings in the preferred release group so that
        # album-context text searches stay within the expected release (Phase 5).
        if preferred_release_group and parsed.release_group_id == preferred_release_group:
            sim = min(sim + 0.10, 1.0)
        if sim > best_sim:
            best_sim = sim
            best = parsed

    if best is None or best_sim < confidence_threshold:
        logger.debug("No confident MB match for %r / %r (best=%.2f)", title, artist, best_sim)
        return None

    logger.info("MB match: %r → %s (sim=%.2f)", title, best.recording_id, best_sim)
    best.score = best_sim  # expose local similarity to callers
    return best


# ── Staged Lucene retrieval (Phase 4) ─────────────────────────────────────────
# Instead of one fuzzy structured query, build a sequence of explicit-field Lucene
# queries from most to least specific and run them SEQUENTIALLY, short-circuiting
# as soon as the accumulated pool contains a strong match. This widens retrieval
# breadth for noisy titles without query explosion (budget: ≤4 queries/track,
# never parallelised — MB throttles to 1 req/s).

_LUCENE_SPECIALS = re.compile(r'([+\-!(){}\[\]^"~*?:\\/])')

# Title tokens dropped in the modifier-stripped fallback stage so a noisy YouTube
# title ("… (Official Live Video) [Remastered]") can still reach the canonical
# MB recording. We REMOVE these here (vs. extract_modifiers which only flags them).
_MODIFIER_STOPWORDS = frozenset({
    "live", "remix", "remixed", "acoustic", "cover", "karaoke", "instrumental",
    "version", "remaster", "remastered", "official", "video", "audio", "lyrics",
    "lyric", "explicit", "clean", "hd", "hq", "feat", "ft", "featuring",
    "unplugged", "session", "edit", "radio",
})


def _lucene_escape(term: str) -> str:
    """Backslash-escape Lucene syntax so a user term is a safe query fragment."""
    term = term.replace("&&", " ").replace("||", " ")
    return _LUCENE_SPECIALS.sub(r"\\\1", term).strip()


def _lucene_phrase(term: str) -> str:
    """Quote a term as an exact Lucene phrase (escape embedded quote/backslash)."""
    inner = term.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{inner}"'


def _lucene_tokens(text: str) -> list[str]:
    return [t for t in re.split(r"\s+", text.strip()) if t]


def _and_field(field: str, text: str) -> str | None:
    """Build ``field:(t1 AND t2 …)`` from escaped, lower-cased tokens, or None.

    Tokens are lower-cased for stable output; MB Lucene text matching is
    case-insensitive so this changes nothing functionally.
    """
    toks = [e for e in (_lucene_escape(t.lower()) for t in _lucene_tokens(text)) if e]
    if not toks:
        return None
    return f"{field}:(" + " AND ".join(toks) + ")"


def _safe_mbid(value: str) -> str:
    """Keep only UUID-legal characters — MBID fields must not be Lucene-escaped."""
    return re.sub(r"[^0-9a-fA-F-]", "", value)


def _staged_recording_queries(
    title: str,
    artist: str,
    duration_seconds: int | None,
    preferred_release_group: str | None,
) -> list[str]:
    """Return Lucene queries from most to least specific (deduped, ≤4)."""
    title = title.strip()
    artist = artist.strip()
    ra = _and_field("artist", artist)
    queries: list[str] = []

    # Stage 1 — strict phrase (+ duration window + release-group when known)
    s1 = f"recording:{_lucene_phrase(title)}"
    if artist:
        s1 += f" AND artist:{_lucene_phrase(artist)}"
    if duration_seconds:
        lo = max(0, duration_seconds - 10) * 1000
        hi = (duration_seconds + 10) * 1000
        s1 += f" AND dur:[{lo} TO {hi}]"
    if preferred_release_group:
        s1 += f" AND rgid:{_safe_mbid(preferred_release_group)}"
    queries.append(s1)

    # Stage 2 — relaxed structured: all tokens present, any order, no duration gate
    rt = _and_field("recording", title)
    if rt:
        queries.append(rt + (f" AND {ra}" if ra else ""))

    # Stage 3 — modifier-stripped title + artist. Strip punctuation to alnum words
    # so bracketed modifiers ("(Live)") don't survive as attached tokens.
    words = re.findall(r"[0-9a-zA-Z']+", title)
    stripped = " ".join(w for w in words if w.lower() not in _MODIFIER_STOPWORDS)
    rt3 = _and_field("recording", stripped)
    if rt3 and stripped.lower() != title.lower():
        queries.append(rt3 + (f" AND {ra}" if ra else ""))

    # Stage 4 — title-only (drop artist constraint entirely)
    rt4 = _and_field("recording", stripped or title)
    if rt4:
        queries.append(rt4)

    # Dedup preserving order, cap at the 4-query budget.
    seen: set[str] = set()
    out: list[str] = []
    for q in queries:
        if q not in seen:
            seen.add(q)
            out.append(q)
    return out[:4]


def _staged_recording_search(
    title: str,
    artist: str,
    duration_seconds: int | None,
    limit: int,
    preferred_release_group: str | None,
) -> tuple[list[dict], bool]:
    """Run staged queries sequentially, stopping once the pool is strong enough.

    Returns (merged raw recording dicts (deduped by MBID, first-seen order),
    complete). complete=False means at least one staged query failed even after
    retries — the pool may be missing candidates, so it must not be cached.
    """
    merged: dict[str, dict] = {}
    complete = True
    for q in _staged_recording_queries(title, artist, duration_seconds, preferred_release_group):
        try:
            result = _mb_call("MB staged search", lambda: musicbrainzngs.search_recordings(query=q, limit=limit))
        except Exception as exc:
            logger.warning("MB staged query failed (%s): %s", q, exc)
            complete = False
            continue
        for rec in result.get("recording-list") or []:
            if isinstance(rec, dict):
                rid = str(rec.get("id", ""))
                if rid and rid not in merged:
                    merged[rid] = rec
        # Sufficiency: stop as soon as any candidate clears the confidence bar.
        best = 0.0
        for rec in merged.values():
            parsed = _parse_recording(rec)
            best = max(best, track_similarity(
                title, artist, duration_seconds,
                parsed.title, parsed.artist, parsed.duration_seconds,
            ))
            if best >= DEDUP_THRESHOLD:
                break
        logger.debug("MB staged: %d candidates after %r (best_sim=%.2f)", len(merged), q, best)
        if best >= DEDUP_THRESHOLD:
            break
    return list(merged.values()), complete


def get_recording_candidates(
    title: str,
    artist: str,
    duration_seconds: int | None = None,
    cache_dir: Path | None = None,
    preferred_release_group: str | None = None,
    min_sim: float = 0.40,
    limit: int = 10,
) -> list[tuple["MBRecording", float]]:
    """Return all plausible (recording, text_sim) pairs for multi-signal ranking.

    Retrieval uses staged explicit-field Lucene queries (see
    :func:`_staged_recording_search`). The low min_sim floor lets the caller apply
    additional signals (user query intent, AcoustID boost) before choosing the
    winner and applying the final confidence threshold.
    """
    # Key includes duration + release-group because they shape the staged pool.
    key = f"cand:{_cache_key(title, artist)}:{duration_seconds or 0}:{preferred_release_group or ''}"
    raw: dict[str, object] | None = None
    if cache_dir is not None:
        raw = _load_cache(cache_dir, key)

    if raw is None:
        records, complete = _staged_recording_search(
            title, artist, duration_seconds, limit, preferred_release_group
        )
        raw = {"recording-list": records}
        # Only cache complete pools — a pool missing candidates because a staged
        # query failed transiently must not become a lasting false negative.
        if cache_dir is not None and complete:
            _save_cache(cache_dir, key, raw)
    else:
        logger.debug("MB cache hit (candidates): %s", key)

    recordings = raw.get("recording-list") or []
    if not isinstance(recordings, list):
        return []

    out: list[tuple[MBRecording, float]] = []
    for rec in recordings:
        if not isinstance(rec, dict):
            continue
        parsed = _parse_recording(rec)
        sim = track_similarity(
            title, artist, duration_seconds,
            parsed.title, parsed.artist, parsed.duration_seconds,
        )
        # Phase 5: strong cohesion bias — keep tracks anchored to a release group
        # the user already owns (was +0.05; too weak to beat alternate editions).
        if preferred_release_group and parsed.release_group_id == preferred_release_group:
            sim = min(sim + 0.10, 1.0)
        if sim >= min_sim:
            out.append((parsed, sim))

    out.sort(key=lambda x: x[1], reverse=True)
    return out


def search_recordings_free(
    query: str,
    limit: int = 10,
    cache_dir: Path | None = None,
    duration_seconds: int | None = None,
) -> list[MBRecording]:
    """Free-form MB recording search for the manual review lookup.

    Splits on ' - ' to extract 'Artist - Title' prefix; otherwise treats whole
    string as the recording title with no artist filter.

    Re-ranks results using a blend of MB's text relevance score and local
    title/artist/duration similarity so that exact matches surface above
    live versions, tribute covers, or same-title tracks by other artists.
    """
    if " - " in query:
        parts = query.split(" - ", 1)
        artist_q, title_q = parts[0].strip(), parts[1].strip()
    else:
        artist_q, title_q = "", query.strip()

    # Use limit in the cache key so "load more" fetches fresh results
    key = f"free:{limit}:{_cache_key(title_q or query, artist_q)}"
    raw: dict[str, object] | None = None
    if cache_dir is not None:
        raw = _load_cache(cache_dir, key)

    if raw is None:
        try:
            result = _mb_call("MB free search", lambda: musicbrainzngs.search_recordings(
                recording=title_q or query,
                artistname=artist_q or None,
                limit=limit,
            ))
            raw = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB free search failed for %r: %s", query, exc)
            return []

    records = [
        _parse_recording(rec)
        for rec in (raw.get("recording-list") or [])
        if isinstance(rec, dict)
    ]

    # Re-rank: blend MB relevance with local title/artist/duration similarity.
    # This surfaces exact artist+title matches above live versions, tributes,
    # and same-title tracks by other artists that MB may score similarly.
    from service.search.matcher import artist_similarity
    ref_title = title_q or query
    for rec in records:
        t_sim = title_similarity(ref_title, rec.title)
        a_sim = artist_similarity(artist_q, rec.artist) if artist_q else 0.5
        local_sim = t_sim * 0.6 + a_sim * 0.4
        if duration_seconds and rec.duration_seconds:
            diff = abs(duration_seconds - rec.duration_seconds)
            if diff <= 10:
                local_sim = min(local_sim + 0.1, 1.0)
            elif diff > 60:
                local_sim = min(local_sim, 0.75)
        rec.score = 0.5 * rec.score + 0.5 * local_sim

    records.sort(key=lambda r: r.score, reverse=True)
    return records[:limit]


def search_artists(
    name: str,
    limit: int = 10,
    cache_dir: Path | None = None,
) -> list[MBArtist]:
    """Search MB for artists by name. Returns ranked candidates."""
    # A compact lookup must not cap later discography searches for the same name.
    key = f"artist_search:{limit}:{_cache_key(name, '')}"

    raw: dict[str, object] | None = None
    if cache_dir is not None:
        raw = _load_cache(cache_dir, key)

    if raw is None:
        try:
            result = _mb_call("MB artist search", lambda: musicbrainzngs.search_artists(artist=name, limit=limit))
            raw = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB artist search failed for %r: %s", name, exc)
            return []

    artists: list[MBArtist] = []
    for a in raw.get("artist-list") or []:
        if not isinstance(a, dict):
            continue
        artists.append(MBArtist(
            artist_id=str(a.get("id", "")),
            name=str(a.get("name", "")),
            disambiguation=str(a.get("disambiguation") or "") or None,
            score=int(a.get("ext:score", 0)) / 100.0,
        ))
    return artists[:limit]


def _parse_artist_tags(a: dict[str, object], limit: int = 4) -> list[str]:
    """Top tag names from an artist search/lookup dict, most-voted first."""
    tags = a.get("tag-list") or []
    scored: list[tuple[int, str]] = []
    for t in tags:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        try:
            count = int(t.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        scored.append((count, str(t["name"])))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [name for _, name in scored[:limit]]


# MB special-purpose artists (https://musicbrainz.org/doc/Style/Unknown_and_untitled/Special_purpose_artist)
# rank absurdly high in tag searches because every compilation links them —
# never useful as a browse/discovery result.
_SPECIAL_PURPOSE_ARTIST_IDS = {
    "89ad4ac3-39f7-470e-963a-56509c546377",  # Various Artists
    "125ec42a-7229-4250-afc5-e057484327fe",  # [unknown]
    "f731ccc4-e22a-43af-a747-64213329e088",  # [anonymous]
    "9be7f096-97ec-4615-8957-8d40b5dcbc41",  # [traditional]
    "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",  # [no artist]
}


def search_artists_by_tag(
    tag: str,
    limit: int = 20,
    cache_dir: Path | None = None,
) -> list[MBArtist]:
    """Browse MB artists by genre/folksonomy tag (e.g. "shoegaze", "jazz").

    Uses the artist search index's tag field, so results are ranked by MB's
    own relevance score. Each hit carries its top tags for display.
    Special-purpose artists (Various Artists, [unknown], …) are dropped.
    """
    key = f"artist_tag_search:{_cache_key(tag, '')}"
    raw = _load_cache(cache_dir, key) if cache_dir else None
    if raw is None:
        try:
            result = _mb_call("MB artist tag search", lambda: musicbrainzngs.search_artists(
                tag=tag, limit=limit
            ))
            raw = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB artist tag search failed for %r: %s", tag, exc)
            return []

    artists: list[MBArtist] = []
    for a in raw.get("artist-list") or []:
        if not isinstance(a, dict) or str(a.get("id", "")) in _SPECIAL_PURPOSE_ARTIST_IDS:
            continue
        artists.append(MBArtist(
            artist_id=str(a.get("id", "")),
            name=str(a.get("name", "")),
            disambiguation=str(a.get("disambiguation") or "") or None,
            score=int(a.get("ext:score", 0)) / 100.0,
            tags=_parse_artist_tags(a),
        ))
    return artists


def search_release_groups(
    artist: str,
    album: str,
    limit: int = 8,
    cache_dir: Path | None = None,
    *,
    albums_only: bool = False,
) -> list[MBReleaseGroupMatch]:
    """Search MB by release title, optionally narrowing by artist and type."""
    key = f"rg_search:{limit}:{albums_only}:{_cache_key(album, artist)}"
    raw = _load_cache(cache_dir, key) if cache_dir else None
    if raw is None:
        fields = {"releasegroup": album}
        if artist:
            fields["artist"] = artist
        if albums_only:
            fields["primarytype"] = "album"
        try:
            result = _mb_call("MB release-group search", lambda: musicbrainzngs.search_release_groups(
                limit=limit, **fields
            ))
            raw = dict(result)
            if cache_dir:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB release group search failed: %s", exc)
            return []

    return [
        _release_group_match(rg)
        for rg in raw.get("release-group-list") or [] if isinstance(rg, dict)
    ]


def _release_group_match(rg: dict) -> MBReleaseGroupMatch:
    credit = parse_artist_credit(rg.get("artist-credit"))
    return MBReleaseGroupMatch(
        release_group_id=str(rg.get("id", "")),
        title=str(rg.get("title", "")),
        artist=credit.primary,
        release_type=str(rg.get("type") or rg.get("primary-type") or ""),
        year=str(rg.get("first-release-date") or "")[:4],
        disambiguation=str(rg.get("disambiguation") or ""),
        artist_credit=credit.full,
    )


def _album_query(text: str) -> str | None:
    """Every word has to be in the title or the artist's name, so "discovery daft punk",
    "daft punk" and "discovery" all find the album."""
    words = [e for e in (_lucene_escape(t.lower()) for t in _lucene_tokens(text)) if e]
    if not words:
        return None
    return " AND ".join(
        [f"(releasegroup:({w})^3 OR artist:({w}))" for w in words]
        + ["primarytype:(album OR ep)", "status:official"]
    )


def search_albums(
    text: str, limit: int = 12, cache_dir: Path | None = None
) -> list[MBReleaseGroupMatch]:
    """Albums for what somebody typed in a search bar, the well-known ones first.

    MusicBrainz ranks by the text alone, which puts forty other albums called
    "Nevermind" beside Nirvana's. How many editions an album has had tells them apart.
    """
    query = _album_query(text)
    if query is None:
        return []
    key = f"album_search:{_cache_key(text, '')}"
    raw = _load_cache(cache_dir, key) if cache_dir else None
    if raw is None:
        try:
            raw = dict(_mb_call("MB album search", lambda: musicbrainzngs.search_release_groups(
                query=query, limit=_PAGE_SIZE
            )))
        except Exception as exc:
            logger.warning("MB album search failed for %r: %s", text, exc)
            raise TransientError(str(exc)) from exc
        if cache_dir:
            _save_cache(cache_dir, key, raw)

    wanted = set(re.findall(r"\w+", text.lower()))

    def rank(rg: dict) -> float:
        editions = len(rg.get("release-list") or [])
        score = int(rg.get("ext:score") or 0) / 100 + 0.35 * math.log1p(editions)
        if set(re.findall(r"\w+", str(rg.get("title", "")).lower())) == wanted:
            score += 0.3
        return score - (0.6 if rg.get("secondary-type-list") else 0)

    found = [rg for rg in raw.get("release-group-list") or [] if isinstance(rg, dict)]
    return [_release_group_match(rg) for rg in sorted(found, key=rank, reverse=True)[:limit]]


_PAGE_SIZE = 100  # the most MusicBrainz gives at a time
_OFFICIAL_KNOWN = ("Album", "EP")  # the types _browse_albums asks about


def _release_groups_key(artist_mbid: str) -> str:
    return f"artist_rg_v3:{artist_mbid}"


def _progress_key(artist_mbid: str) -> str:
    return f"artist_rg_progress_v2:{artist_mbid}"


def _browse_albums(artist_mbid: str, offset: int) -> dict:
    """A page of the official albums and EPs. musicbrainzngs has no argument for the
    status, without which bootlegs outnumber them (Nirvana: 452 instead of 21)."""
    return musicbrainzngs.musicbrainz._do_mb_query("release-group", "", [], {
        "artist": artist_mbid,
        "type": "album|ep",
        "release-group-status": "website-default",
        "limit": _PAGE_SIZE,
        "offset": offset,
    })


def _browse_all(artist_mbid: str, offset: int) -> dict:
    return musicbrainzngs.browse_release_groups(
        artist=artist_mbid, limit=_PAGE_SIZE, offset=offset
    )


def _fetch_release_groups(artist_mbid: str, cache_dir: Path | None) -> dict:
    """Every release group, a page at a time, going on where an earlier attempt stopped.

    The official albums and EPs are asked for by themselves, right after the first page.
    That is what tells them from the bootlegs, and for an artist with many pages it gives
    something worth showing early (``get_early_release_groups``).
    """
    progress = (
        _load_cache(cache_dir, _progress_key(artist_mbid), _PROGRESS_TTL) if cache_dir else None
    )
    if progress is None:
        try:
            result = _mb_call("MB artist fetch", lambda: musicbrainzngs.get_artist_by_id(artist_mbid))
        except Exception as exc:
            logger.warning("MB artist fetch failed for %s: %s", artist_mbid, exc)
            return {"artist_name": "Unknown Artist", "found": {}, "official": []}
        progress = {
            "artist_name": str(result.get("artist", {}).get("name") or "Unknown Artist"),
            "found": {},  # by id, because the two lists overlap
            "official": [],  # the ids that the list of official albums and EPs had
            "all": {"offset": 0, "done": False},
            "albums": {"offset": 0, "done": False},
        }

    found: dict[str, dict] = progress["found"]

    def fetch_page(name, browse) -> None:
        state = progress[name]
        page = _mb_call(
            f"MB browse release-groups ({name})", lambda: browse(artist_mbid, state["offset"])
        )
        groups = page.get("release-group-list") or []
        for group in groups:
            found[str(group.get("id", ""))] = group
            if name == "albums":
                progress["official"].append(str(group.get("id", "")))
        state["offset"] += len(groups)
        state["done"] = not groups or state["offset"] >= int(page.get("release-group-count") or 0)
        if cache_dir is not None:
            _save_cache(cache_dir, _progress_key(artist_mbid), progress)

    try:
        if not progress["all"]["offset"]:
            fetch_page("all", _browse_all)
        if any(group.get("primary-type", group.get("type")) in _OFFICIAL_KNOWN for group in found.values()) or (
            not progress["all"]["done"]
        ):
            while not progress["albums"]["done"]:
                fetch_page("albums", _browse_albums)
        while not progress["all"]["done"]:
            fetch_page("all", _browse_all)
    except Exception as exc:
        # What we have is shown but not cached as the answer; the next attempt goes on.
        logger.warning("MB browse_release_groups stopped for %s: %s", artist_mbid, exc)
    else:
        if cache_dir is not None:
            _save_cache(cache_dir, _release_groups_key(artist_mbid), {
                "artist_name": progress["artist_name"], "release_groups": list(found.values()),
                "official": progress["official"],
            })
            _cache_path(cache_dir, _progress_key(artist_mbid)).unlink(missing_ok=True)
    return progress


def get_artist_release_groups(
    artist_mbid: str,
    cache_dir: Path | None = None,
    *,
    max_age: float = _CACHE_TTL,
) -> tuple[str, list[MBReleaseGroup]]:
    """Get artist name and all release groups from MusicBrainz.

    Returns (artist_name, release_groups), oldest first.
    """
    cached = (
        _load_cache(cache_dir, _release_groups_key(artist_mbid), max_age) if cache_dir else None
    )
    if cached is not None:
        artist_name = str(cached.get("artist_name") or "Unknown Artist")
        return artist_name, _parse_release_groups(
            cached.get("release_groups") or [], cached.get("official") or []
        )

    found = _fetch_release_groups(artist_mbid, cache_dir)
    return found["artist_name"], _parse_release_groups(
        list(found["found"].values()), found["official"]
    )


def get_early_release_groups(
    artist_mbid: str, cache_dir: Path
) -> tuple[str, list[MBReleaseGroup]] | None:
    """What a running lookup has found, once every official album and EP is in it."""
    progress = _load_cache(cache_dir, _progress_key(artist_mbid), _PROGRESS_TTL)
    if progress is None or not progress["albums"]["done"]:
        return None
    return progress["artist_name"], _parse_release_groups(
        list(progress["found"].values()), progress["official"]
    )


def knows_all_release_groups(artist_mbid: str, cache_dir: Path) -> bool:
    """False while a lookup is running, and after one that stopped halfway."""
    return _cache_path(cache_dir, _release_groups_key(artist_mbid)).exists()


def _parse_release_groups(raw_rgs: list[dict], official: Iterable[str]) -> list[MBReleaseGroup]:
    """``official`` holds the ids of the official albums and EPs. When it is empty the
    question was not answered, and nothing is called a bootleg."""
    known = set(official)
    groups: list[MBReleaseGroup] = []
    for rg in raw_rgs:
        if not isinstance(rg, dict):
            continue
        rg_type = str(rg.get("type") or rg.get("primary-type") or "Other")
        date = str(rg.get("first-release-date") or "")
        year: int | None = None
        if date and len(date) >= 4:
            try:
                year = int(date[:4])
            except ValueError:
                pass
        groups.append(MBReleaseGroup(
            release_group_id=str(rg.get("id", "")),
            title=str(rg.get("title", "")),
            year=year,
            release_type=rg_type,
            official=(
                not known
                or rg.get("primary-type", rg_type) not in _OFFICIAL_KNOWN
                or str(rg.get("id", "")) in known
            ),
        ))

    groups.sort(key=lambda g: (g.year or 0, g.title))
    return groups


@dataclass
class MBRelatedArtist:
    artist_id: str
    name: str
    relation: str  # human label: "member", "collaboration", "tribute", …
    disambiguation: str
    description: str = ""  # the relation as a sentence: "Former member of Nirvana (drums)"
    # "group" shares members or an identity with the artist, "guest" has worked with them.
    kind: str = "group"


# Artist–artist relation types worth surfacing for discovery, in display order.
# Personal relations (married, sibling, parent, …) are deliberately excluded —
# the rail answers "who else might I want to hear", not "who do they know".
_RELATED_ARTIST_TYPES: dict[str, str] = {
    "member of band": "member",
    "collaboration": "collaboration",
    "is person": "same person",
    "subgroup": "subgroup",
    "founder": "founder",
    "supporting musician": "supporting musician",
    "vocal supporting musician": "supporting vocalist",
    "instrumental supporting musician": "supporting musician",
    "tribute": "tribute",
}
_GUEST_RELATIONS = frozenset({
    "supporting musician", "vocal supporting musician", "instrumental supporting musician",
    "tribute",
})
# What MusicBrainz' relation says about the related artist, {} being the artist whose
# page it is on. First when the related artist is the one who does it ("backward": they
# are the member), then the other way round.
_RELATION_SENTENCES: dict[str, tuple[str, str]] = {
    "member of band": ("Member of {}", "{} is a member"),
    "collaboration": ("Part of {}", "A project with {}"),
    "is person": ("The person behind {}", "Another name for {}"),
    "subgroup": ("A group within {}", "{} is part of this group"),
    "founder": ("Founded {}", "Founded by {}"),
    "supporting musician": ("Has played with {}", "{} has played with them"),
    "vocal supporting musician": ("Has sung with {}", "{} has sung with them"),
    "instrumental supporting musician": ("Has played with {}", "{} has played with them"),
    "tribute": ("A tribute to {}", "{} is a tribute to them"),
}


def _describe_relation(rel: dict, artist_name: str) -> str:
    rel_type = str(rel.get("type") or "")
    by_them, to_them = _RELATION_SENTENCES[rel_type]
    backward = rel.get("direction") == "backward"
    sentence = (by_them if backward else to_them).format(artist_name or "this artist")
    if rel_type == "member of band" and str(rel.get("ended") or "") == "true":
        sentence = (
            sentence.replace("Member of", "Former member of", 1) if backward
            else sentence.replace("is a member", "was a member", 1)
        )
    played = [a for a in rel.get("attribute-list") or [] if isinstance(a, str)
              and a not in ("original", "eponymous", "additional", "founder", "minor")]
    if played and rel_type not in ("tribute", "is person"):
        sentence += f" ({', '.join(played[:2])})"
    return sentence


def get_related_artists(
    artist_mbid: str,
    cache_dir: Path | None = None,
    *,
    max_age: float = _CACHE_TTL,
) -> list[MBRelatedArtist]:
    """Musically-related artists via MB artist-artist relationships.

    Band members, side projects, collaborations, personas. MusicBrainz has nothing on
    who sounds alike; that is ``metadata/similar.py``.
    Deduped by artist id, ordered by relation type relevance.
    """
    key = f"artist_rels:{artist_mbid}"
    raw = _load_cache(cache_dir, key, max_age) if cache_dir else None
    if raw is None:
        try:
            result = _mb_call("MB artist relationships", lambda: musicbrainzngs.get_artist_by_id(
                artist_mbid, includes=["artist-rels"]
            ))
            raw = dict(result)
            if cache_dir:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB artist-rels fetch failed for %s: %s", artist_mbid, exc)
            return []

    source = raw.get("artist") or {}
    rels = source.get("artist-relation-list") or []
    type_rank = {t: i for i, t in enumerate(_RELATED_ARTIST_TYPES)}
    seen: set[str] = set()
    ranked: list[tuple[int, MBRelatedArtist]] = []
    for rel in rels:
        if not isinstance(rel, dict):
            continue
        rel_type = str(rel.get("type") or "")
        label = _RELATED_ARTIST_TYPES.get(rel_type)
        target = rel.get("artist") or {}
        target_id = str(target.get("id") or "")
        if not label or not target_id or target_id == artist_mbid or target_id in seen:
            continue
        seen.add(target_id)
        ranked.append((type_rank[rel_type], MBRelatedArtist(
            artist_id=target_id,
            name=str(target.get("name") or "Unknown"),
            relation=label,
            disambiguation=str(target.get("disambiguation") or ""),
            description=_describe_relation(rel, str(source.get("name") or "")),
            kind="guest" if rel_type in _GUEST_RELATIONS else "group",
        )))
    ranked.sort(key=lambda pair: pair[0])
    return [artist for _, artist in ranked]


def get_recording_by_id(
    recording_id: str,
    cache_dir: Path | None = None,
) -> MBRecording | None:
    """Fetch a specific MB recording by its ID (for re-tagging)."""
    key = f"mbid:{recording_id}"

    raw: dict[str, object] | None = None
    if cache_dir is not None:
        raw = _load_cache(cache_dir, key)

    if raw is None:
        try:
            result = _mb_call("MB recording fetch", lambda: musicbrainzngs.get_recording_by_id(
                recording_id,
                includes=["artists", "releases", "media", "isrcs"],
            ))
            raw = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB get_recording_by_id failed for %s: %s", recording_id, exc)
            return None

    rec = raw.get("recording")
    if not rec or not isinstance(rec, dict):
        return None
    return _parse_recording(rec)


def get_release_group_genres(
    release_group_id: str,
    cache_dir: Path | None = None,
    max_genres: int = 5,
) -> list[str]:
    """Return the top folksonomy genre tags for a MB release group, sorted by vote count.

    Returns an empty list on any error.
    """
    key = f"rg_tags:{release_group_id}"

    raw: dict[str, object] | None = None
    if cache_dir is not None:
        raw = _load_cache(cache_dir, key)

    if raw is None:
        try:
            result = _mb_call("MB release-group tags", lambda: musicbrainzngs.get_release_group_by_id(
                release_group_id,
                includes=["tags"],
            ))
            raw = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key, raw)
        except Exception as exc:
            logger.warning("MB release group tags fetch failed for %s: %s", release_group_id, exc)
            return []

    rg = raw.get("release-group") or {}
    if not isinstance(rg, dict):
        return []

    tags = rg.get("tag-list") or []
    if not isinstance(tags, list):
        return []

    scored: list[tuple[int, str]] = []
    for tag in tags:
        if not isinstance(tag, dict):
            continue
        name = str(tag.get("name") or "").strip()
        count = int(tag.get("count") or 0)
        if name and count > 0:
            scored.append((count, name))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [name for _, name in scored[:max_genres]]


# MB medium `format` substrings that denote a video side rather than audio.
_VIDEO_MEDIUM_HINTS = ("dvd", "blu-ray", "bluray", "vhs", "vcd", "umd", "video")


@dataclass
class MBTrack:
    number: int
    title: str
    duration_seconds: int | None
    recording_id: str | None
    # Disc (audio medium) this track sits on. None for single-disc releases so
    # everything downstream keeps today's behaviour; 1..N on multi-disc releases.
    disc: int | None = None
    # Per-track PERFORMER, which on a various-artists compilation is nothing like
    # the release artist. `artist` is the primary credit alone (what ARTIST and
    # any artist-identity tag must use); `artist_credit` keeps the full flattened
    # phrase when a guest was collapsed out of it, else None.
    artist: str = ""
    artist_id: str | None = None
    artist_credit: str | None = None
    artist_guests: str | None = None


@dataclass
class MBReleaseTracks:
    """A release's track list plus the release-level facts callers need.

    Returned instead of a bare tuple because compilation detection needs the
    release's own credited artist, which the tuple had no room for. Iterating or
    unpacking is deliberately not supported — read the fields by name.
    """

    album_title: str
    release_id: str | None
    year: int | None
    tracks: list[MBTrack]
    # The release's credited artist. "Various Artists" (with the special MBID) on
    # a compilation; the real artist on a normal album.
    artist: str = ""
    artist_id: str | None = None
    # True when this release should be filed under one shared album artist rather
    # than a real main artist — see `is_various_artists_release`.
    is_compilation: bool = False


def is_various_artists_release(
    *,
    release_credit: MBArtistCredit,
    tracks: list[MBTrack],
    threshold: float = 0.5,
    min_tracks: int = 3,
) -> bool:
    """Decide whether a release is a various-artists compilation.

    Two signals, strongest first:

    1. The release is credited to MusicBrainz' "Various Artists" artist (by MBID,
       or by name when the MBID is absent).
    2. Heuristic: at least `threshold` of the tracks have a different primary
       artist than the release itself. Compared by MBID when both sides have one,
       by name otherwise.

    The release group's secondary type "Compilation" is deliberately NOT a signal:
    MB applies it to every greatest-hits record, including single-artist ones
    (Bjørn Eidsvåg — "De beste"), which belong under their artist, not under
    Various Artists. What matters is whether the tracks are actually by different
    artists.
    """
    if release_credit.is_various_artists:
        return True

    # Too few tracks to say anything: a 2-track single with a guest spot would
    # otherwise trip the ratio.
    if len(tracks) < min_tracks:
        return False
    if not (release_credit.primary or release_credit.primary_id):
        return False

    differing = 0
    for t in tracks:
        if release_credit.primary_id and t.artist_id:
            same = t.artist_id == release_credit.primary_id
        elif t.artist:
            # Prefix match so "X" still counts as itself when a track is credited
            # "X & Y" and MB gave us no IDs to compare.
            name = t.artist.strip().lower()
            head = release_credit.primary.strip().lower()
            same = bool(head) and (name == head or name.startswith(head))
        else:
            # No evidence either way — don't let a blank credit vote.
            continue
        if not same:
            differing += 1

    return (differing / len(tracks)) >= threshold


def get_release_group_tracks(
    release_group_id: str,
    cache_dir: Path | None = None,
    *,
    max_age: float = _CACHE_TTL,
) -> MBReleaseTracks:
    """Fetch the track list for the primary release of a release group.

    Makes 2 MB API calls: one to find the first official release, one to fetch
    its tracks. Both responses are cached. `year` is the original release year
    from the release group's first-release-date.
    """
    key_rg = f"rg_tracks:{release_group_id}"
    raw_rg: dict[str, object] | None = None
    if cache_dir is not None:
        raw_rg = _load_cache(cache_dir, key_rg, max_age)

    if raw_rg is None:
        try:
            result = _mb_call("MB release-group fetch", lambda: musicbrainzngs.get_release_group_by_id(
                release_group_id,
                includes=["releases"],
            ))
            raw_rg = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key_rg, raw_rg)
        except Exception as exc:
            logger.warning("MB release group fetch failed for %s: %s", release_group_id, exc)
            return MBReleaseTracks("Unknown Album", None, None, [])

    rg_data = raw_rg.get("release-group") or {}
    if not isinstance(rg_data, dict):
        return MBReleaseTracks("Unknown Album", None, None, [])

    album_title = str(rg_data.get("title") or "Unknown Album")

    rg_year: int | None = None
    rg_date = str(rg_data.get("first-release-date") or "")
    if rg_date and len(rg_date) >= 4:
        try:
            rg_year = int(rg_date[:4])
        except ValueError:
            pass

    releases = rg_data.get("release-list") or []
    if not isinstance(releases, list) or not releases:
        return MBReleaseTracks(album_title, None, rg_year, [])

    # Prefer an official release; fall back to first
    release_id: str | None = None
    for rel in releases:
        if isinstance(rel, dict):
            release_id = str(rel.get("id") or "")
            if rel.get("status", "").lower() == "official":
                break

    if not release_id:
        return MBReleaseTracks(album_title, None, rg_year, [])

    return _fetch_release_tracks(release_id, album_title, rg_year, cache_dir, max_age)


def _fetch_release_tracks(
    release_id: str,
    album_title: str = "Unknown Album",
    rg_year: int | None = None,
    cache_dir: Path | None = None,
    max_age: float = _CACHE_TTL,
) -> MBReleaseTracks:
    """Fetch the track list, per-track credits and compilation verdict for a release."""
    # v2: entries cached before per-track artist credits were fetched hold no
    # credit data, and a stale hit would silently produce artist-less tracks.
    key_rel = f"release_tracks_v2:{release_id}"
    raw_rel: dict[str, object] | None = None
    if cache_dir is not None:
        raw_rel = _load_cache(cache_dir, key_rel, max_age)

    if raw_rel is None:
        try:
            result = _mb_call("MB release fetch", lambda: musicbrainzngs.get_release_by_id(
                release_id,
                # artist-credits carries the per-track performer, which on a
                # various-artists compilation is the only place it exists.
                includes=["recordings", "media", "artist-credits"],
            ))
            raw_rel = dict(result)
            if cache_dir is not None:
                _save_cache(cache_dir, key_rel, raw_rel)
        except Exception as exc:
            logger.warning("MB release fetch failed for %s: %s", release_id, exc)
            return MBReleaseTracks(album_title, release_id, rg_year, [])

    tracks: list[MBTrack] = []
    rel_data = raw_rel.get("release") or {}
    if not isinstance(rel_data, dict):
        return MBReleaseTracks(album_title, release_id, rg_year, [])

    album_title = str(rel_data.get("title") or album_title)
    release_credit = parse_artist_credit(rel_data.get("artist-credit"))

    if rg_year is None:
        rel_date = str(rel_data.get("date") or "")
        if rel_date and len(rel_date) >= 4:
            try:
                rg_year = int(rel_date[:4])
            except ValueError:
                pass

    seen_rids: set[str] = set()
    disc_idx = 0
    for medium in rel_data.get("medium-list") or []:
        if not isinstance(medium, dict):
            continue
        # Skip video sides (DualDisc DVD-Video, bonus DVDs/Blu-rays, …). They list
        # the same songs as the audio disc, which otherwise doubles the tracklist
        # (e.g. The Offspring "Greatest Hits" DualDisc), and they aren't audio
        # tracks the user acquires anyway.
        fmt = str(medium.get("format") or "").lower()
        if any(h in fmt for h in _VIDEO_MEDIUM_HINTS):
            continue
        disc_idx += 1
        for t in medium.get("track-list") or []:
            if not isinstance(t, dict):
                continue
            rec = t.get("recording") or {}
            title = str(t.get("title") or (rec.get("title") if isinstance(rec, dict) else None) or "Unknown")
            pos = t.get("position") or t.get("number")
            try:
                number = int(pos) if pos else 0
            except (ValueError, TypeError):
                number = 0
            duration_ms = t.get("length") or (rec.get("length") if isinstance(rec, dict) else None)
            duration_s: int | None = int(int(duration_ms) / 1000) if duration_ms else None
            rid = str(rec.get("id") or "") or None if isinstance(rec, dict) else None
            # Dedupe by recording ID — guards against the same recording appearing
            # on more than one medium of the release.
            if rid:
                if rid in seen_rids:
                    continue
                seen_rids.add(rid)
            # The track's own credit wins; MB omits it when it matches the
            # recording's, so fall back there before the release artist.
            credit = parse_artist_credit(t.get("artist-credit"))
            if not credit.primary and isinstance(rec, dict):
                credit = parse_artist_credit(rec.get("artist-credit"))
            if not credit.primary:
                credit = release_credit
            # ARTIST always gets the primary credit alone — a guest in that tag
            # becomes its own artist entry in Navidrome, which is exactly the
            # fragmentation we are avoiding. The full credit is never lost: it
            # rides along and lands in ORIGINALARTIST.
            tracks.append(MBTrack(
                number=number, title=title, duration_seconds=duration_s,
                recording_id=rid, disc=disc_idx,
                artist=credit.primary, artist_id=credit.primary_id,
                artist_credit=credit.full if credit.has_guest else None,
                artist_guests=credit.guests or None,
            ))

    # Positions restart at 1 on every medium, so a flat sort by number interleaves
    # discs (two "track 1"s, two "track 2"s…). Sort disc-major, and only keep disc
    # numbers when the release actually has more than one audio disc — single-disc
    # albums stay exactly as before (no DISCNUMBER tag, no "NN" prefix change).
    if disc_idx <= 1:
        for t in tracks:
            t.disc = None
    tracks.sort(key=lambda t: (t.disc or 1, t.number))
    return MBReleaseTracks(
        album_title=album_title,
        release_id=release_id,
        year=rg_year,
        tracks=tracks,
        artist=release_credit.primary,
        artist_id=release_credit.primary_id,
        is_compilation=is_various_artists_release(
            release_credit=release_credit, tracks=tracks
        ),
    )


def get_release_tracks_by_id(
    release_id: str,
    cache_dir: Path | None = None,
) -> MBReleaseTracks:
    """Fetch tracks for a known MB release ID (skips the release-group lookup).

    Use when you have musicbrainz_release_id (a specific pressing) rather than
    mb_release_group_id (the abstract release group). Cached.
    """
    return _fetch_release_tracks(release_id, cache_dir=cache_dir)
