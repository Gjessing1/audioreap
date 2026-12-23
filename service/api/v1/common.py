"""Shapes shared by the API's routes."""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession

from service.api.v1.auth import ApiUser, current_user, signed_url
from service.db.session import get_session

User = Annotated[ApiUser, Depends(current_user)]
Session = Annotated[AsyncSession, Depends(get_session)]
# MusicBrainz IDs end up in upstream URLs and cache file names, so nothing else passes.
Mbid = Annotated[
    str, Path(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]


def album_cover_url(release_group_id: str) -> str:
    return signed_url(f"/images/albums/{release_group_id}")


def artist_image_url(name: str) -> str:
    return signed_url("/images/artists", name=name)
