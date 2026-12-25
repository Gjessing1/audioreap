"""Artists that sound alike, by name, from Deezer.

MusicBrainz knows who played in which band, not who else you might like. Deezer answers
that without an account, and already supplies the artist pictures (``routes/artists.py``).
It is asked about an artist's name and nothing else.
"""
from __future__ import annotations

import logging
from pathlib import Path

import httpx

from service.core.normalize import normalize
from service.metadata.backoff import TransientError
from service.metadata.musicbrainz import _cache_key, _load_cache, _save_cache
from service.search.matcher import artist_similarity

logger = logging.getLogger(__name__)

_API = "https://api.deezer.com"
_SAME_NAME = 0.85
_LIMIT = 20


def _get(client: httpx.Client, path: str, **params: str | int) -> list[dict]:
    try:
        response = client.get(f"{_API}{path}", params=params)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TransientError(f"Deezer can't be reached: {exc}") from exc
    if "error" in body:  # its quota answers 200
        raise TransientError(f"Deezer refused: {body['error']}")
    return [item for item in body.get("data") or [] if isinstance(item, dict)]


def get_similar_artists(name: str, cache_dir: Path | None = None) -> list[str]:
    """Names of similar artists, the most similar first. Empty when Deezer doesn't know
    the artist; raises TransientError when it can't be asked."""
    key = f"similar:{_cache_key(name, '')}"
    cached = _load_cache(cache_dir, key) if cache_dir else None
    if cached is not None:
        return [str(n) for n in cached.get("names") or []]  # type: ignore[attr-defined]

    names: list[str] = []
    with httpx.Client(timeout=8.0) as client:
        found = _get(client, "/search/artist", q=name, limit=5)
        match = next(
            (a for a in found if artist_similarity(name, str(a.get("name") or "")) >= _SAME_NAME),
            None,
        )
        if match is not None:
            related = _get(client, f"/artist/{match['id']}/related", limit=_LIMIT)
            names = [
                str(a["name"]) for a in related
                if a.get("name") and normalize(str(a["name"])) != normalize(name)
            ]
    if cache_dir is not None:
        _save_cache(cache_dir, key, {"names": names})
    return names
