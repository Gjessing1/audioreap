"""Covers and artist pictures for things the library doesn't have, cached here.

Signed rather than signed-in: see auth.py.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from service.api.routes.artists import artist_portrait
from service.api.v1.auth import require_signature
from service.api.v1.common import Mbid
from service.config import settings
from service.metadata.artwork import release_group_cover
from service.metadata.backoff import TransientError

router = APIRouter()

_FOUND = {"Cache-Control": "public, max-age=2592000"}
_MISSING = {"Cache-Control": "public, max-age=86400"}


@router.get("/images/albums/{release_group_id}")
async def album_image(release_group_id: Mbid, request: Request) -> Response:
    require_signature(f"/images/albums/{release_group_id}", request)
    try:
        cover = await release_group_cover(release_group_id, settings.cache_dir)
    except TransientError as exc:
        raise HTTPException(503, "Cover Art Archive can't be reached") from exc
    if cover is None:
        raise HTTPException(404, "No cover", headers=_MISSING)
    return FileResponse(cover, media_type="image/jpeg", headers=_FOUND)


@router.get("/images/artists")
async def artist_image(name: str, request: Request) -> Response:
    require_signature("/images/artists", request)
    picture = await artist_portrait(name, 640)
    if picture is None:
        raise HTTPException(404, "No picture", headers=_MISSING)
    return FileResponse(picture, media_type="image/jpeg", headers=_FOUND)
