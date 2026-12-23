"""Covers and artist pictures for things the library doesn't have, cached here.

Signed rather than signed-in: see auth.py.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from service.api.routes.artists import _auto_artist_image
from service.api.shared import _resize_cover
from service.api.v1.auth import require_signature
from service.api.v1.common import Mbid
from service.config import settings
from service.library.visibility import artist_dir
from service.metadata.backoff import TransientError, get_with_backoff

logger = logging.getLogger(__name__)
router = APIRouter()

_MISS_TTL = 7 * 86400
_FOUND = {"Cache-Control": "public, max-age=2592000"}
_MISSING = {"Cache-Control": "public, max-age=86400"}
_ARTIST_PX = 640

# An artist page asks for every cover at once; Cover Art Archive shouldn't see that.
_fetching = asyncio.Semaphore(4)


async def _album_cover(release_group_id: str) -> Path | None:
    """The cached front cover, fetched on first use. None when there is none."""
    base = settings.cache_dir / "artwork"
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


@router.get("/images/albums/{release_group_id}")
async def album_image(release_group_id: Mbid, request: Request) -> Response:
    require_signature(f"/images/albums/{release_group_id}", request)
    try:
        cover = await _album_cover(release_group_id)
    except TransientError as exc:
        raise HTTPException(503, "Cover Art Archive can't be reached") from exc
    if cover is None:
        raise HTTPException(404, "No cover", headers=_MISSING)
    return FileResponse(cover, media_type="image/jpeg", headers=_FOUND)


@router.get("/images/artists")
async def artist_image(name: str, request: Request) -> Response:
    require_signature("/images/artists", request)
    saved = artist_dir(name) / "artist.jpg"
    source = saved if saved.exists() else await _auto_artist_image(name)
    if source is None:
        raise HTTPException(404, "No picture", headers=_MISSING)
    thumb = settings.cache_dir / "thumbs" / f"api_{source.parent.name}_{source.stem}_{_ARTIST_PX}.jpg"
    if not thumb.exists() or thumb.stat().st_mtime < source.stat().st_mtime:
        art = await asyncio.to_thread(source.read_bytes)
        if await asyncio.to_thread(_resize_cover, art, _ARTIST_PX, thumb) is None:
            thumb = source
    return FileResponse(thumb, media_type="image/jpeg", headers=_FOUND)
