"""Covers and artist pictures for music the library may not have.

Fetched once and kept in the cache, so a page full of them neither waits on Cover Art
Archive again nor tells it, from the browser, what is being looked at. The JSON API has
the same pictures behind signed addresses (``api/v1/images.py``).
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Query
from fastapi.responses import FileResponse, Response

from service.api.routes.artists import artist_portrait
from service.config import settings
from service.metadata.artwork import release_group_cover
from service.metadata.backoff import TransientError

router = APIRouter()

_FOUND = {"Cache-Control": "public, max-age=2592000"}
# The page shows its plain tile when a picture fails to load, so a miss is a plain 404.
_MISSING = {"Cache-Control": "public, max-age=86400"}


@router.get("/images/albums/{release_group_id}")
async def album_cover(
    release_group_id: Annotated[
        str, Path(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    ],
) -> Response:
    try:
        cover = await release_group_cover(release_group_id, settings.cache_dir)
    except TransientError:
        return Response(status_code=503)
    if cover is None:
        return Response(status_code=404, headers=_MISSING)
    return FileResponse(cover, media_type="image/jpeg", headers=_FOUND)


@router.get("/images/artists")
async def artist_picture(name: Annotated[str, Query(min_length=1, max_length=300)]) -> Response:
    picture = await artist_portrait(name, 320)
    if picture is None:
        return Response(status_code=404, headers=_MISSING)
    return FileResponse(picture, media_type="image/jpeg", headers=_FOUND)
