"""Artwork fetcher.

Priority: Cover Art Archive (MB release art) → provider thumbnail URL → nothing.
Returns raw JPEG/PNG bytes or None.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import struct
import time
from pathlib import Path

import httpx

from service.metadata.backoff import TransientError, get_with_backoff

logger = logging.getLogger(__name__)

_TIMEOUT = 20.0
_CAA_FRONT = "https://coverartarchive.org/release/{release_mbid}/front-500"
_MIN_COVER_PX = 300       # used for automatic CAA fetches
_MIN_USER_COVER_PX = 150  # minimum for user-supplied art (upload / search pick)


def _image_too_small(data: bytes, min_px: int = _MIN_COVER_PX) -> bool:
    """Return True if the image dimensions are below min_px."""
    try:
        if data[:8] == b'\x89PNG\r\n\x1a\n':  # PNG
            w = struct.unpack('>I', data[16:20])[0]
            h = struct.unpack('>I', data[20:24])[0]
            return w < min_px or h < min_px
        if data[:2] == b'\xff\xd8':  # JPEG — scan for SOF marker
            i = 2
            while i + 4 < len(data):
                if data[i] != 0xff:
                    break
                marker = data[i + 1]
                seg_len = struct.unpack('>H', data[i + 2:i + 4])[0]
                if marker in (0xc0, 0xc1, 0xc2, 0xc3):
                    h = struct.unpack('>H', data[i + 5:i + 7])[0]
                    w = struct.unpack('>H', data[i + 7:i + 9])[0]
                    return w < min_px or h < min_px
                i += 2 + seg_len
    except Exception:
        pass
    return False  # Unknown format or parse error — don't reject


async def fetch_from_caa(release_mbid: str) -> bytes | None:
    """Fetch front cover from MusicBrainz Cover Art Archive.

    Retries transient failures (429/5xx/network) with backoff so a CAA blip
    isn't treated the same as "no art exists"; a 404 stays a definitive miss.
    """
    url = _CAA_FRONT.format(release_mbid=release_mbid)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
            resp = await get_with_backoff(client, url, label="CAA")
            if resp is not None:
                return resp.content
            logger.debug("CAA has no front cover for %s", release_mbid)
    except TransientError as exc:
        logger.warning("CAA unreachable for %s after retries: %s", release_mbid, exc)
    except Exception as exc:
        logger.debug("CAA fetch failed for %s: %s", release_mbid, exc)
    return None


async def fetch_from_url(url: str) -> bytes | None:
    """Fetch artwork from an arbitrary URL (provider thumbnail etc.)."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
            resp = await get_with_backoff(client, url, label="artwork URL")
            if resp is not None:
                content_type = resp.headers.get("content-type", "")
                if "image" in content_type:
                    return resp.content
    except TransientError as exc:
        logger.warning("Artwork URL unreachable after retries (%s): %s", url, exc)
    except Exception as exc:
        logger.debug("Artwork URL fetch failed for %s: %s", url, exc)
    return None


async def fetch_artwork(
    release_mbid: str | None = None,
    thumbnail_url: str | None = None,
    cache_dir: Path | None = None,
) -> bytes | None:
    """Fetch artwork with fallback chain. Returns bytes or None."""
    # Check disk cache first
    if cache_dir is not None:
        cache_key = release_mbid or (
            hashlib.sha1((thumbnail_url or "").encode()).hexdigest()
        )
        cache_path = cache_dir / "artwork" / f"{cache_key}.jpg"
        if cache_path.exists():
            return cache_path.read_bytes()

    art: bytes | None = None

    if release_mbid:
        art = await fetch_from_caa(release_mbid)
        if art and _image_too_small(art):
            logger.debug("CAA cover for %s is below %dpx — discarding", release_mbid, _MIN_COVER_PX)
            art = None

    if art is None and thumbnail_url:
        art = await fetch_from_url(thumbnail_url)

    # Write to cache
    if art and cache_dir is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(art)

    return art


_MISS_TTL = 7 * 86400
# A discography asks for every cover at once; Cover Art Archive shouldn't see that.
_fetching = asyncio.Semaphore(4)


async def release_group_cover(release_group_id: str, cache_dir: Path) -> Path | None:
    """The front cover of an album we may not have: the cached file, fetched on first use.
    None when there is none; raises TransientError when that can't be known now."""
    base = cache_dir / "artwork"
    cover = base / f"rg_{release_group_id}.jpg"
    miss = base / f"rg_{release_group_id}.miss"
    if cover.exists():
        return cover
    if miss.exists() and time.time() - miss.stat().st_mtime < _MISS_TTL:
        return None
    async with _fetching:
        if cover.exists():
            return cover
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await get_with_backoff(
                client,
                f"https://coverartarchive.org/release-group/{release_group_id}/front-500",
                retries=1,
                label="CAA release group",
            )
        base.mkdir(parents=True, exist_ok=True)
        if resp is None or not resp.headers.get("content-type", "").startswith("image/"):
            miss.touch()
            return None
        tmp = cover.with_suffix(".tmp")
        tmp.write_bytes(resp.content)
        tmp.replace(cover)
        return cover
