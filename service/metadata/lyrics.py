"""Lyrics fetcher — LRCLIB (https://lrclib.net).

Free, open, no API key. Returns synced (LRC, timestamped) lyrics when available,
falling back to plain text. Lyrics are written as a ``.lrc`` sidecar next to the
audio file (same basename), which Navidrome reads natively and serves over the
Subsonic / OpenSubsonic ``getLyricsBySongId`` API — so every client benefits,
not just one.

Where LRCLIB knows when each word is sung, the sidecar is Enhanced LRC: the same
line timestamps with ``<mm:ss.xxx>`` marks between the words. Navidrome turns the
marks into word timing for clients that ask for it.

Sidecars sit alongside the audio like ``cover.jpg``; audio file tags are never
modified by this module.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median

import httpx
import yaml

from service.metadata.backoff import TransientError, get_with_backoff

logger = logging.getLogger(__name__)

_TIMEOUT = 15.0
_GET_URL = "https://lrclib.net/api/get"
_SEARCH_URL = "https://lrclib.net/api/search"
# LRCLIB asks clients to identify themselves with a descriptive User-Agent.
_USER_AGENT = "audioreap (https://github.com/Gjessing1/audioreap)"


@dataclass
class LyricsResult:
    synced: str | None       # LRC with [mm:ss.xx] timestamps, and word marks if known
    plain: str | None        # plain text fallback
    instrumental: bool = False

    @property
    def best(self) -> str | None:
        """The text to write to a sidecar — prefer synced over plain."""
        return self.synced or self.plain


def lrc_sidecar_path(audio_path: Path) -> Path:
    """Return the ``.lrc`` sidecar path for an audio file (same basename)."""
    return audio_path.with_suffix(".lrc")


def has_lyrics_sidecar(audio_path: Path) -> bool:
    """True if a non-empty .lrc sidecar already exists for this file."""
    p = lrc_sidecar_path(audio_path)
    try:
        return p.exists() and p.stat().st_size > 0
    except OSError:
        return False


# A synced LRC line begins with a timestamp like ``[01:23.45]`` — a digit right
# after the bracket distinguishes it from metadata tags such as ``[ar:...]``.
_TIMESTAMP_RE = re.compile(r"^\[\d{1,2}:\d{2}")


def sidecar_is_synced(audio_path: Path) -> bool:
    """True if the .lrc sidecar exists and contains synced (timestamped) lyrics.

    Plain-text sidecars (and missing ones) return False — used to find tracks
    that could be upgraded to a synced version if LRCLIB now has one.
    """
    p = lrc_sidecar_path(audio_path)
    try:
        if not (p.exists() and p.stat().st_size > 0):
            return False
        for line in p.read_text(encoding="utf-8").splitlines():
            if _TIMESTAMP_RE.match(line.strip()):
                return True
        return False
    except OSError:
        return False


# A word mark inside an Enhanced LRC line, like ``<01:23.45>``.
_WORD_MARK_RE = re.compile(r"<\d{1,3}:\d{2}(?:\.\d{1,3})?>")


def has_word_marks(text: str) -> bool:
    """True if the lyrics say when each word is sung, not only each line."""
    return _WORD_MARK_RE.search(text) is not None


def _mark(value: str) -> str:
    ms = int(value)
    return f"{ms // 60000:02d}:{ms % 60000 // 1000:02d}.{ms % 1000:03d}"


def lyricsfile_to_lrc(raw: str) -> str | None:
    """Turn LRCLIB's word-timed ``lyricsfile`` (YAML) into Enhanced LRC.

    Returns None when it has no word timing or isn't the format we know, so the
    caller falls back to the ordinary line-timed text.
    """
    try:
        # BaseLoader keeps every value as text. The safe loader reads an unquoted
        # word like "on", "off" or "no" as a boolean, and LRCLIB doesn't quote them.
        data = yaml.load(raw, Loader=yaml.BaseLoader)
        if not isinstance(data, dict) or data.get("version") != "1.0":
            return None
        out: list[str] = []
        for line in sorted(data.get("lines") or [], key=lambda item: int(item["start_ms"])):
            text = f"[{_mark(line['start_ms'])}]"
            words = line.get("words") or []
            if not words:
                out.append(text + " ".join(line["text"].split()))
                continue
            for word in words:
                text += f"<{_mark(word['start_ms'])}>" + re.sub(r"\s+", " ", word["text"])
            end = words[-1].get("end_ms") or line.get("end_ms")
            if end is not None:
                text = text.rstrip() + f"<{_mark(end)}>"
            out.append(text)
    except (yaml.YAMLError, AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.debug("LRCLIB lyricsfile not understood: %r", exc)
        return None
    lrc = "\n".join(out)
    return lrc if has_word_marks(lrc) else None


async def _get_json(client: httpx.AsyncClient, url: str, params: dict) -> object | None:
    """GET with backoff (shared helper) — parsed JSON on 200, None on 4xx.

    Raises :class:`TransientError` when retries are exhausted on a retryable
    condition; the caller uses the exception to avoid caching a false miss.
    """
    resp = await get_with_backoff(client, url, params=params, label="LRCLIB")
    return resp.json() if resp is not None else None


def _parse(payload: dict) -> LyricsResult | None:
    """Map an LRCLIB record to a LyricsResult, or None if it carries nothing."""
    if not isinstance(payload, dict):
        return None
    if payload.get("instrumental"):
        return LyricsResult(synced=None, plain=None, instrumental=True)
    synced = lyricsfile_to_lrc(payload.get("lyricsfile") or "")
    synced = synced or (payload.get("syncedLyrics") or "").strip() or None
    plain = (payload.get("plainLyrics") or "").strip() or None
    if not synced and not plain:
        return None
    return LyricsResult(synced=synced, plain=plain)


async def fetch_lyrics(
    *,
    artist: str | None,
    title: str | None,
    album: str | None = None,
    duration_seconds: int | None = None,
    cache_dir: Path | None = None,
) -> LyricsResult | None:
    """Fetch lyrics from LRCLIB. Returns None when nothing usable is found.

    Tries the precise ``/api/get`` endpoint first (artist+title+album+duration,
    which LRCLIB matches against its database with a small duration tolerance),
    then falls back to ``/api/search`` and takes the first hit with lyrics.
    """
    if not title or not artist:
        return None

    # Disk cache (keyed on the query, not a recording ID — lyrics have no MBID)
    cache_path: Path | None = None
    if cache_dir is not None:
        import hashlib
        key = hashlib.sha1(
            f"{artist}\x00{title}\x00{album or ''}\x00{duration_seconds or ''}".encode()
        ).hexdigest()
        cache_path = cache_dir / "lyrics" / f"{key}.lrc"
        if cache_path.exists():
            try:
                text = cache_path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            if text == "\x00MISS":
                return None
            if text:
                # Heuristic: synced lyrics contain a leading timestamp bracket.
                synced = text if "[" in text.split("\n", 1)[0] else None
                return LyricsResult(synced=synced, plain=None if synced else text)

    headers = {"User-Agent": _USER_AGENT}
    result: LyricsResult | None = None
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, headers=headers) as client:
            params: dict[str, str] = {"artist_name": artist, "track_name": title}
            if album:
                params["album_name"] = album
            if duration_seconds:
                params["duration"] = str(int(duration_seconds))
            payload = await _get_json(client, _GET_URL, params)
            if isinstance(payload, dict):
                result = _parse(payload)

            if result is None:
                # Looser search — first result that actually carries lyrics.
                sp = {"track_name": title, "artist_name": artist}
                hits = await _get_json(client, _SEARCH_URL, sp)
                if isinstance(hits, list):
                    for rec in hits:
                        result = _parse(rec)
                        if result is not None:
                            break
    except TransientError as exc:
        # Rate-limited / server-side / network failure after retries — return None
        # WITHOUT caching, so this track is retried on the next backfill run rather
        # than being poisoned as a permanent miss.
        logger.debug("LRCLIB transient failure for %r — %r: %s", artist, title, exc)
        return None
    except Exception as exc:
        logger.debug("LRCLIB fetch failed for %r — %r: %s", artist, title, exc)
        return None

    # Cache the outcome (including a miss marker so we don't re-hit LRCLIB).
    if cache_path is not None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            if result is not None and result.best:
                cache_path.write_text(result.best, encoding="utf-8")
            else:
                cache_path.write_text("\x00MISS", encoding="utf-8")
        except OSError:
            pass

    if result is not None and result.instrumental:
        return result  # caller decides; nothing to write but it's a real answer
    return result


# Any [mm:ss] / [mm:ss.xx] / [mm:ss.xxx] timestamp, and the <…> word marks of
# Enhanced LRC, which have to move together with their line.
# The \d after '[' keeps metadata tags like [ar:...] / [offset:...] untouched.
_SHIFT_TS_RE = re.compile(r"([\[<])(\d{1,3}):(\d{2}(?:\.\d{1,3})?)([\]>])")


def shift_lrc(text: str, offset_seconds: float) -> str:
    """Shift every LRC timestamp by offset_seconds (positive = lyrics later).

    Preserves each timestamp's fractional precision ([01:23.45] stays 2-digit,
    [01:23] stays whole-second) and clamps at 00:00 — a shift can never produce
    a negative time. Metadata tags ([ar:], [ti:], [offset:], …) are untouched.
    """
    def _repl(m: re.Match[str]) -> str:
        opening, minutes, sec_str, closing = m.groups()
        digits = len(sec_str.split(".")[1]) if "." in sec_str else 0
        total = max(0.0, int(minutes) * 60 + float(sec_str) + offset_seconds)
        total = round(total, digits)
        mm, ss = int(total // 60), total - int(total // 60) * 60
        if digits:
            return f"{opening}{mm:02d}:{ss:0{3 + digits}.{digits}f}{closing}"
        return f"{opening}{mm:02d}:{int(ss):02d}{closing}"

    return _SHIFT_TS_RE.sub(_repl, text)


_LINE_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]")


def _timed_lines(text: str) -> list[tuple[float, str]]:
    """Every sung line as (seconds, its letters and digits), in time order."""
    lines: list[tuple[float, str]] = []
    for raw in text.splitlines():
        words = _WORD_MARK_RE.sub("", _LINE_TS_RE.sub("", raw))
        words = "".join(char for char in words.casefold() if char.isalnum())
        if words:
            for minutes, seconds in _LINE_TS_RE.findall(raw):
                lines.append((int(minutes) * 60 + float(seconds), words))
    return sorted(lines)


def fit_word_timing(current: str, words: str) -> str | None:
    """Word-timed lyrics to replace ``current`` with, or None to leave it alone.

    The sidecar may have been corrected by hand or moved with *Adjust sync*, and
    LRCLIB may have answered with another recording. So the text has to match, and
    the new times are moved by the same amount as the old ones were.
    """
    old, new = _timed_lines(current), _timed_lines(words)
    matcher = SequenceMatcher(None, [t for _, t in old], [t for _, t in new], autojunk=False)
    shifts = [
        old[block.a + i][0] - new[block.b + i][0]
        for block in matcher.get_matching_blocks()
        for i in range(block.size)
    ]
    if not old or len(shifts) < 0.8 * max(len(old), len(new)):
        return None
    shift = median(shifts)
    if sum(abs(s - shift) <= 0.5 for s in shifts) < 0.8 * len(shifts):
        return None
    # Two people timing the same song differ by this much; it isn't a correction.
    return words if abs(shift) < 0.2 else shift_lrc(words, shift)


def write_lrc_sidecar(audio_path: Path, text: str) -> bool:
    """Write LRC/plain lyrics to the .lrc sidecar next to audio_path.

    Returns True on success. Best-effort: never raises.
    """
    try:
        dest = lrc_sidecar_path(audio_path)
        dest.write_text(text, encoding="utf-8")
        return True
    except OSError as exc:
        logger.debug("Lyrics sidecar write failed for %s: %s", audio_path, exc)
        return False
